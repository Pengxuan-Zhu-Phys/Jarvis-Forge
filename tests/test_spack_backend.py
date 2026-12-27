"""Forge/Spack boundary tests; no scientific packages or network are required."""

from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shlex
import sys
import subprocess
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from rich.console import Console
import yaml

from jarvis_forge import bootstrap_patch, spack_backend as b
from jarvis_forge.apt_progress import AptProgress
from jarvis_forge.apt_profiles import active_home, switch
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeError, ForgeHome, read_json, write_json

pytestmark = pytest.mark.usefixtures("linux_apt")


@pytest.mark.parametrize(
    "requested,expected",
    [
        ("libgsl-dev", "libgsl-dev"),
        ("sqlite3=3.46", "sqlite3@=3.46"),
        ("gfortran=15", "gfortran@=15"),
        ("libeigen3-dev>=3.4", "libeigen3-dev@3.4:"),
        ("gsl<=2.8", "gsl@:2.8"),
        ("root@6.36 +python ^python@3.13", "root@6.36 +python ^python@3.13"),
    ],
)
def test_spec_translation(requested, expected):
    assert b.normalize(requested) == expected


@pytest.mark.parametrize(
    "requested", ["", "--help", "-e /tmp", "gsl\n--help", "gsl\x00"]
)
def test_spec_options_are_not_commands(requested):
    with pytest.raises(ForgeError):
        b.normalize(requested)


@pytest.mark.parametrize("terminal", [False, True])
def test_linux_source_install_bootstraps_missing_patch_and_reuses_it(tmp_path, monkeypatch, terminal):
    home = ForgeHome(tmp_path / "forge")
    op = tmp_path / "operation"
    op.mkdir()
    host_bin = tmp_path / "host-bin"
    host_bin.mkdir()
    for name in ("cc", "make"):
        (host_bin / name).symlink_to("/bin/sh")
    monkeypatch.setenv("PATH", str(host_bin))
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(b, "sys", SimpleNamespace(platform="linux", executable=sys.executable))
    monkeypatch.setattr(b, "command", lambda home, args, envdir: args)
    monkeypatch.setattr(bootstrap_patch, "host", lambda: {
        "system": "almalinux", "version": "9.9", "machine": "x86_64", "libc": "glibc 2.34",
    })
    archive_data = b"GNU patch archive fixture"
    checksum = sha256(archive_data).hexdigest()
    monkeypatch.setattr(bootstrap_patch, "SOURCE", {**bootstrap_patch.SOURCE, "sha256": checksum})
    downloads = tmp_path / "downloads"
    curl = host_bin / "curl"
    curl.write_text(
        '#!/bin/sh\nif [ "$1" = --dump-header ]; then\n'
        f'    printf "HTTP/1.1 200 OK\\r\\nContent-Length: {len(archive_data)}\\r\\n\\r\\n" > "$2"\n'
        'fi\nwhile [ "$1" != --output ]; do shift; done\n'
        f"printf '%s' {shlex.quote(archive_data.decode())} > \"$2\"\n"
        f"printf '%s\\n' fetched >> {shlex.quote(str(downloads))}\n"
    )
    curl.chmod(0o700)
    phases = []
    contexts = []
    screen = io.StringIO()
    progress = AptProgress(Console(file=screen, force_terminal=terminal, width=110))

    def unpack(archive, target):
        assert archive.read_bytes() == archive_data
        (target / f"patch-{bootstrap_patch.VERSION}/src").mkdir(parents=True)

    def build(argv, cwd, context, logs, label, timeout, progress, **kwargs):
        phases.append(label)
        if label == "bootstrap-patch-build":
            assert argv == [str(host_bin / "make"), "-j", "4"]
            binary = cwd / "src/patch"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o700)

    def run(argv, cwd, context, logs, label, *args, **kwargs):
        contexts.append(context.read_text())
        (logs / f"command-{label}.stdout.log").write_text("")

    monkeypatch.setattr(bootstrap_patch, "unpack", unpack)
    monkeypatch.setattr(bootstrap_patch, "run_command", build)
    monkeypatch.setattr("jarvis_forge.package_operations.run_command", run)

    b.run(home, b._install_args(4, "only"), op, "install-cache", progress=progress)
    assert not downloads.exists() and "export PATH=" not in contexts[-1]
    b.run(home, ["concretize"], op, "concretize", patch_jobs=4, progress=progress)
    b.run(home, b._install_args(4, "never"), op, "install-source", progress=progress)
    b.run(home, b._install_args(4, "auto"), op, "install-again", progress=progress)
    assert downloads.read_text() == "fetched\n"
    from jarvis_forge.package_operations import archive_path
    assert archive_path(home, bootstrap_patch.SOURCE).read_bytes() == archive_data
    assert phases == ["bootstrap-patch-configure", "bootstrap-patch-build", "bootstrap-patch-verify"]
    binary, = (home.root / "spack/bootstrap-tools").glob("*/bin/patch")
    assert os.access(binary, os.X_OK)
    assert f"export PATH={binary.parent}{os.pathsep}{host_bin}\n" in contexts[-1]
    assert os.environ["PATH"] == str(host_bin)

    (host_bin / "patch").symlink_to("/bin/sh")
    b.run(home, b._install_args(4, "never"), op, "install-with-host-patch")
    assert "export PATH=" not in contexts[-1]
    from rich.text import Text
    rendered = Text.from_ansi(screen.getvalue()).plain
    assert all(message in screen.getvalue() for message in (
        "Fetch GNU patch", "Configure GNU patch", "Build GNU patch", "Verify GNU patch",
    ))
    assert f"GNU patch  {bootstrap_patch.VERSION} · ready" in rendered
    if terminal:
        assert f"{len(archive_data)}/{len(archive_data)} bytes" in screen.getvalue()
        assert not progress.live.tasks and not progress.live.live.is_started
    else:
        assert "\x1b[" not in screen.getvalue()


def test_fresh_queries_and_dry_run_are_offline(tmp_path, capsys):
    path = tmp_path / "absent"
    for args in [
        ["apt", "list"],
        ["apt", "sources"],
        ["apt", "show", "gsl"],
    ]:
        assert main(["--home", str(path), *args, "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"]
    assert not path.exists()


def test_legacy_data_is_not_a_backend(tmp_path):
    from jarvis_forge.apt_profiles import active_home

    home = ForgeHome(tmp_path / "forge")
    write_json(
        home.root / "packages.json", {"schema_version": 1, "active": {}, "manual": []}
    )
    assert active_home(home).root == home.root / "profiles/default"
    with pytest.raises(ForgeError, match="archived"):
        b.current(home)


@pytest.mark.parametrize(
    "selection,which_status,uses_python3",
    [("system", "127", True), ("system", "0", False), ("3.13.15", "127", False)],
)
def test_python3_fallback_only_for_missing_system_pyenv_python(
    tmp_path, monkeypatch, selection, which_status, uses_python3,
):
    shims = tmp_path / "shims"
    shims.mkdir()
    shim = shims / "python"
    shim.write_text("#!/bin/sh\nexit 127\n")
    shim.chmod(0o755)
    pyenv = tmp_path / "pyenv"
    pyenv.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        '    root) printf "%s\\n" "$PYENV_ROOT" ;;\n'
        '    version-name) printf "%s\\n" "$PYENV_VERSION" ;;\n'
        '    which) exit "$TEST_PYENV_WHICH_STATUS" ;;\nesac\n'
    )
    pyenv.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PYENV_ROOT", str(tmp_path))
    monkeypatch.setenv("PYENV_VERSION", selection)
    monkeypatch.setenv("TEST_PYENV_WHICH_STATUS", which_status)
    if uses_python3:
        assert b._probe_external_python(str(shim), system_python3=sys.executable)["executable"] == sys.executable
    else:
        with pytest.raises(ForgeError, match="Cannot use selected Python"):
            b._probe_external_python(str(shim), system_python3=sys.executable)


@pytest.fixture
def managed(tmp_path, monkeypatch):
    home = ForgeHome(tmp_path / "forge")
    home.initialize()
    engine = b.root(home) / "spack-1.2.2"
    (engine / "bin").mkdir(parents=True)
    (engine / "bin/spack").write_text("# placeholder, execution is intercepted")
    # Runtime activation executes the pinned entry adapter. The fake engine
    # supplies its module boundary while preserving each test's script body.
    modules = engine / "lib/spack/spack"
    modules.mkdir(parents=True)
    (modules / "__init__.py").write_text("")
    (modules / "main.py").write_text("import runpy, sys\ndef main():\n    runpy.run_path(sys.argv[0], run_name='__main__')\n")
    (modules / "stage.py").write_text("class Stage:\n    def __init__(self, name=None, path=None): pass\n")
    (modules / "store.py").write_text("def use_store(path, extra_data=None): pass\n")
    (modules / "bootstrap").mkdir()
    (modules / "bootstrap/__init__.py").write_text("")
    (modules / "bootstrap/config.py").write_text("def is_bootstrapping(): return False\n")
    (modules / "util").mkdir()
    (modules / "util/__init__.py").write_text("")
    (modules / "util/gpg.py").write_text("class Gpg: pass\n")


    write_json(
        home.root / "spack/backend.json",
        {
            "schema_version": 1,
            "backend": "spack",
            "engine": str(engine),
            "python": {
                "executable": sys.executable,
                "version": "3.13.13",
                "prefix": sys.prefix,
            },
            "repository_commit": b.REPO_COMMIT,
        },
    )
    config = b.root(home) / "config"
    config.mkdir()
    repo = b.root(home) / "repositories/previous/spack_repo/jforge"
    repo.mkdir(parents=True)
    (repo / "repo.yaml").write_text("repo: {namespace: jforge, api: v2.2}\n")
    write_json(home.root / "spack/recipes.json", {"repository": str(repo)})
    (config / "repos.yaml").write_text(yaml.safe_dump({"repos": {"jforge": str(repo)}}))
    (config / "mirrors.yaml").write_text("mirrors: {}\n")
    b._config(home,repo,{"executable":sys.executable,"prefix":sys.prefix,"base_prefix":sys.base_prefix,"version":"3.13.13"})
    calls = []

    def inventory():
        return [{key:value for key,value in read_json(file).items() if key in {"name","version","hash","prefix","external","installed","spec","node","root"}} for file in (home.root/"pkg").glob("*/metadata.json")]

    def run(home, args, op, label, **kw):
        calls.append((args, kw))
        if label.startswith('database-'):return '{}'
        if label=='inventory':
            write_json(Path(args[-1]),{'database':{}})
            return json.dumps({'packages':inventory()})
        if args[0]=='concretize':
            if not (kw['envdir']/'spack.lock').exists():write_json(kw['envdir']/'spack.lock',{'roots':[],'concrete_specs':{}})
        if args[0] == "install" and (home.root / "fail").exists():
            raise ForgeError("fixture install failed", code=1)
        if args[0] == "python":
            env = kw["envdir"]
            roots = yaml.safe_load((env / "spack.yaml").read_text())["spack"]["specs"]
            names = {b.name_of(r) for r in roots}
            if "fixture-app" in names:
                names.add("fixture-lib")
            rows = []
            for name in sorted(names):
                prefix = home.root / "pkg" / (name+"-1.0")
                installed = label == "installed" or prefix.is_dir()
                if label == "installed":
                    prefix.mkdir(parents=True, exist_ok=True)
                rows.append(
                    dict(
                        name=name,
                        version="1.0",
                        hash="hash-" + name,
                        prefix=str(prefix),
                        external=False,
                        installed=installed,
                        root=name in {b.name_of(r) for r in roots},
                        spec=name + "@1.0",
                        node={},
                    )
                )
            if args[0] == "python":
                return json.dumps({"packages": rows, "modifications": [],"inventory":inventory()})
        if args[0] == "list":
            return "fixture-app\nfixture-lib\n"
        return ""

    monkeypatch.setattr(b, "run", run)
    return home, calls


@pytest.mark.parametrize("policy", ["only", "never"])
@pytest.mark.parametrize("dependency_target", ["x86_64", "x86_64_v3"])
def test_profile_target_applies_to_the_complete_spack_dag(managed, monkeypatch, policy, dependency_target):
    home, calls = managed
    cfg = b.root(home) / "config/packages.yaml"
    cfg.write_text("packages: {fixture-lib: {require: '+shared'}}\n")
    run = b.run

    def concrete(home, args, op, label, **kwargs):
        output = run(home, args, op, label, **kwargs)
        if label == "concretize":
            candidate = yaml.safe_load((kwargs["envdir"] / ".jforge-config/packages.yaml").read_text())["packages"]
            assert candidate["all"]["require"] == ["target=x86_64"]
            assert candidate["fixture-lib"]["require"] == ["+shared", "target=x86_64"]
        if label in {"dag", "plan", "installed"}:
            value = json.loads(output)
            # The incompatible node may exist only in the DAG as a historical build dep.
            if label == "plan" and policy == "only":
                value["packages"] = [p for p in value["packages"] if p["root"]]
            for pkg in value["packages"]:
                target = "x86_64" if pkg["root"] else dependency_target
                pkg["node"] = {"arch": {"target": {"name": target}}}
            return json.dumps(value)
        return output

    monkeypatch.setattr(b, "run", concrete)
    if dependency_target == "x86_64":
        assert b.transact(home, "install", ["fixture-app"], cache=policy, target="x86_64")["state_committed"]
    else:
        with pytest.raises(ForgeError, match=r"fixture-lib \(x86_64_v3\)"):
            b.transact(home, "install", ["fixture-app"], cache=policy, target="x86_64")
        assert not any(args[0] == "install" for args, _ in calls)
        assert not (home.root / "packages.json").exists()



def test_transaction_dependency_snapshot_and_cache_policy(managed):
    home, calls = managed
    result = b.transact(home, "install", ["fixture-app"], cache="only")
    assert result["state_committed"]
    assert {p["name"] for p in result["packages"]} == {"fixture-app", "fixture-lib"}
    assert [p["name"] for p in result["packages"] if p["automatic"]] == ["fixture-lib"]
    argv = next(a for a, k in calls if a[0] == "install")
    assert argv[argv.index("--use-buildcache") + 1] == "only"
    assert "--verbose" in argv and "--show-log-on-error" in argv
    assert (Path(result["path"]) / "plan.json").is_file()
    assert Path(result["activation"]).is_file()
    assert read_json(home.root / "packages.json")["spack"]["roots"] == ["fixture-app"]


@pytest.mark.parametrize("cache", ["only", "never", "auto"])
def test_pinned_deprecated_versions_are_scoped_to_the_candidate(managed, monkeypatch, cache):
    home, calls = managed
    original = b.root(home) / "config/config.yaml"
    tree = {"root": str(home.root / "pkg"), "padded_length": False,"projections": {"all": "{name}-{version}"}}
    original.write_text(yaml.safe_dump({"config": {"deprecated": False, "install_tree": tree}}))
    run = b.run

    def deprecated(home, args, op, label, **kwargs):
        config = yaml.safe_load((kwargs["envdir"] / ".jforge-config/config.yaml").read_text())
        assert config["config"]["deprecated"] is True
        result = run(home, args, op, label, **kwargs)
        if args[0] == "python" and "tree" not in args:
            snapshot = json.loads(result)
            for package in snapshot["packages"]:
                package["deprecated"] = package["name"] == "fixture-app"
            return json.dumps(snapshot)
        return result

    monkeypatch.setattr(b, "run", deprecated)
    allowed = {"fixture-app": "1.0"}
    result = b.transact(home, "install", ["fixture-app"], cache=cache, deprecated_versions=allowed)
    assert result["state_committed"]
    assert result["deprecated_versions"] == allowed
    assert any(args[0] == "install" for args, _ in calls)
    assert yaml.safe_load(original.read_text())["config"]["deprecated"] is False
    assert read_json(Path(result["path"]) / "deprecation-policy.json")["deprecated_versions"] == allowed


@pytest.mark.parametrize("name,version", [("fixture-lib", "1.0"), ("fixture-app", "0.9")])
def test_preset_permission_rejects_other_deprecated_versions_before_install(managed, monkeypatch, name, version):
    home, calls = managed
    run = b.run

    def deprecated(home, args, op, label, **kwargs):
        result = run(home, args, op, label, **kwargs)
        if label == "dag":
            snapshot = json.loads(result)
            for package in snapshot["packages"]:
                if package["name"] == name:
                    package.update(version=version, deprecated=True)
            return json.dumps(snapshot)
        return result

    monkeypatch.setattr(b, "run", deprecated)
    with pytest.raises(ForgeError, match=f"unapproved deprecated versions: {name}@{version}"):
        b.transact(home, "install", ["fixture-app"], deprecated_versions={"fixture-app": "1.0"})
    assert not any(args[0] == "install" for args, _ in calls)
    assert not (home.root / "packages.json").exists()


def test_regular_apt_does_not_inherit_a_global_deprecation_override(managed, monkeypatch):
    home, _ = managed
    tree = {"root": str(home.root / "pkg"), "padded_length": False,"projections": {"all": "{name}-{version}"}}
    (b.root(home) / "config/config.yaml").write_text(
        yaml.safe_dump({"config": {"deprecated": True, "install_tree": tree}}))
    result = b.transact(home, "check", ["fixture-app"])
    candidate = Path(result["path"]) / "candidate-environment/.jforge-config/config.yaml"
    assert yaml.safe_load(candidate.read_text())["config"]["deprecated"] is False
    assert result["deprecated_versions"] == {}


def test_bound_profile_inherits_only_its_tool_suite_permissions(managed, monkeypatch):
    from jarvis_forge import toolchains

    home, _ = managed
    permission = {"fixture-app": "1.0"}
    monkeypatch.setattr(toolchains, "binding", lambda home: {"deprecated_versions": permission})
    monkeypatch.setattr(toolchains, "spack_requirements", lambda record, packages: None)
    monkeypatch.setattr(toolchains, "validate_plan", lambda *args: None)
    result = b.transact(home, "check", ["fixture-app"])
    assert result["deprecated_versions"] == permission
    candidate = Path(result["path"]) / "candidate-environment/.jforge-config/config.yaml"
    assert yaml.safe_load(candidate.read_text())["config"]["deprecated"] is True


@pytest.mark.parametrize("value", [{"gcc": "13:"}, {"gcc": "*"}, {"gcc": True}, ["gcc@13.3.0"]])
def test_deprecated_permissions_require_exact_versions(managed, value):
    home, calls = managed
    with pytest.raises(ForgeError, match="exact package versions"):
        b.transact(home, "install", ["fixture-app"], deprecated_versions=value)
    assert not calls


@pytest.mark.parametrize('shell',['bash','zsh'])
def test_profile_fonts_follow_apt_activation(managed,monkeypatch,shell):
    home,_=managed
    def adapter(_home,_envdir,revision):
        rows=read_json(revision/'snapshot.json')['modifications']
        return ''.join(f"export {row['name']}={shlex.quote(row['value'])}\n" for row in rows)
    monkeypatch.setattr(b,'_adapter_script',adapter)
    b.transact(home,'install',['fixture-app'],cache='never')
    directories=[home.root/'pkg'/f'{name}-1.0/share/fonts' for name in ('fixture-app','fixture-lib')]
    for directory in directories:
        directory.mkdir(parents=True);(directory/'face.ttf').touch()
    first=b.transact(home,'install',['fixture-app'],cache='never')
    entry=Path(first['activation']);config=entry.with_name('fonts.conf')
    assert [Path(row.text) for row in ElementTree.parse(config).findall('dir')][:2]==directories
    output=subprocess.check_output([shell,'-c','source "$1"; printf "%s" "$FONTCONFIG_FILE"','test',str(entry)],text=True)
    assert output==str(config)
    b.transact(home,'remove',['fixture-app'],confirm=lambda plan:None)
    assert not config.exists() and not (home.root/'pkg/fixture-app-1.0').exists()
    assert (home.root/'pkg/fixture-lib-1.0').is_dir()
    assert str(config) not in read_json(entry.with_name('snapshot.json'))['modifications']


def named_layout(home):
    (b.root(home) / 'config/config.yaml').write_text(yaml.safe_dump({'config':{'install_tree':{
        'root':str(home.root / 'pkg'), 'padded_length':False, 'projections':{'all':'{name}-{version}'}}}}))


def candidate_document(calls):
    envdir = next(kw["envdir"] for args, kw in calls if args and args[0] == "concretize")
    return yaml.safe_load((envdir / "spack.yaml").read_text())["spack"]


@pytest.mark.parametrize("phase", ["plan", "source-plan"])
def test_package_plans_reject_a_bundled_python_before_installing_it(managed, monkeypatch, phase):
    home, calls = managed
    named_layout(home)
    run = b.run

    def bundled_python(home, args, op, label, **kwargs):
        if label == "install-cache" and phase == "source-plan":
            write_json(op / "command-install-cache.json", {"status": "failed", "exit_code": 1})
            raise ForgeError("Cache miss", code=1)
        output = run(home, args, op, label, **kwargs)
        if label == phase:
            plan = json.loads(output)
            plan["packages"].append({"name": "python-venv", "external": False,
                                     "prefix": str(home.root / "store/python-venv")})
            return json.dumps(plan)
        return output

    monkeypatch.setattr(b, "run", bundled_python)
    with pytest.raises(ForgeError, match="Forge requires the external Python"):
        b.transact(home, "install", ["fixture-app"])
    assert not (home.root / "packages.json").exists()
    assert not [args for args, _ in calls if args[0] == "install"]


def test_apt_activation_leaves_the_shell_python_on_path(managed, monkeypatch):
    home, _ = managed
    run = b.run
    python = b.settings(home)["python"]
    prefix = Path(python["prefix"])

    def external_python(home, args, op, label, **kwargs):
        output = run(home, args, op, label, **kwargs)
        if label not in {"plan", "installed"}:
            return output
        snapshot = json.loads(output)
        for name in ("python", "python-venv"):
            snapshot["packages"].append({
                "name": name, "external": True, "installed": True, "root": False,
                "prefix": str(prefix), "version": "1", "hash": name, "spec": name,
            })
        snapshot["modifications"] = [
            {"type": "PrependPath", "name": "PATH", "value": str(prefix / "bin")},
            {"type": "PrependPath", "name": "PYTHONPATH", "value": str(prefix / "lib/site-packages")},
            {"type": "PrependPath", "name": "PATH", "value": "/fixture-app/bin"},
        ]
        return json.dumps(snapshot)

    monkeypatch.setattr(b, "run", external_python)
    result = b.transact(home, "install", ["fixture-app"], cache="never")
    environment = Path(result["environment"])
    config = yaml.safe_load((environment / ".jforge-config/packages.yaml").read_text())["packages"]
    assert all(config[name]["buildable"] is False for name in ("python", "python-venv"))
    assert config["python-venv"]["externals"] == [{"prefix": str(prefix), "spec": "python-venv@1.0"}]
    modifications = json.loads((Path(result["activation"]).parent / "modifications.json").read_text())
    assert [m["value"] for m in modifications] == ["/fixture-app/bin"]


def test_bootstrap_requires_a_python_on_the_users_path(tmp_path, monkeypatch):
    home = ForgeHome(tmp_path / "forge")
    home.initialize()
    monkeypatch.setattr(b.shutil, "which", lambda command: "/bin/bash" if command == "bash" else None)
    with pytest.raises(ForgeError, match="No external Python"):
        b.bootstrap(home)
    assert not b.configured(home)


def test_project_python_guard_checks_only_requested_runtime_dependencies(managed, monkeypatch):
    home, calls = managed
    selected = b.settings(home)["python"]
    python = {"name": "python", "hash": "external-python", "external": True,
              "prefix": selected["prefix"], "installed": True, "root": False, "version": selected["version"],
              "spec": "python", "node": {}}
    run = b.run
    link_type = "run"

    def snapshot(home, args, op, label, **kwargs):
        value = run(home, args, op, label, **kwargs)
        if label in {"dag", "plan", "installed"}:
            plan = json.loads(value)
            if label != "installed" or link_type == "run":
                plan["packages"].append(python)
            app = next(p for p in plan["packages"] if p["name"] == "fixture-app")
            app["node"]["dependencies"] = [{"hash": python["hash"], "parameters": {"deptypes": [link_type]}}]
            return json.dumps(plan)
        return value

    monkeypatch.setattr(b, "run", snapshot)
    monkeypatch.setattr(b, "_probe_external_python", lambda executable: {
        **selected, "executable": executable, "prefix": "/other-project-python", "base_prefix": "/other-project-python",
    })
    with pytest.raises(ForgeError, match="does not match apt Python"):
        b.transact(home, "install", ["fixture-app"], cache="never", project_python="/target/python")
    assert not [args for args, _ in calls if args[0] == "install"]
    link_type = "build"
    assert b.transact(home, "install", ["fixture-app"], cache="never", project_python="/target/python")["state_committed"]


def test_runtime_bridge_can_be_republished_from_read_only_sources(managed, monkeypatch, tmp_path):
    home, _ = managed
    source = tmp_path / "readonly"
    source.mkdir()
    bridge = source / "spack_bridge.py"
    bridge.write_bytes(Path(b.__file__).with_name(bridge.name).read_bytes())
    bridge.chmod(0o444)
    monkeypatch.setattr(b, "__file__", str(source / "spack_backend.py"))
    # Keep the normal launcher available where the backend locates its siblings.
    (source / "spack_entry.py").symlink_to(Path(bootstrap_patch.__file__).with_name("spack_entry.py"))
    result = b.transact(home, "install", ["fixture-app"], cache="never")
    published = Path(result["activation"]).with_name(bridge.name)
    assert published.read_bytes() == bridge.read_bytes()
    assert published.stat().st_mode & 0o200
    published.chmod(0o444)
    assert b.transact(home, "install", ["fixture-app"], cache="never")["state_committed"]
    assert published.read_bytes() == bridge.read_bytes()


def test_apt_adapter_uses_stable_isolated_bootstrap_launcher(managed, monkeypatch, tmp_path):
    home, _ = managed
    launcher = tmp_path / "jforge"
    monkeypatch.setenv("JFORGE_CONTROLLER_LAUNCHER", str(launcher))
    result = b.transact(home, "install", ["fixture-app"], cache="never")
    adapter = Path(result["activation"]).with_name("spack-environment.sh")
    assert f"{launcher} __jforge_controller_python" in adapter.read_text()
    assert sys.executable not in adapter.read_text()
    assert b.command(home, ["--version"])[:2] == [sys.executable, "-I"]


def test_legacy_apt_activation_refreshes_without_modifying_evidence(managed, monkeypatch, tmp_path):
    from jarvis_forge.package_operations import environment_path

    home, _ = managed
    monkeypatch.delenv("JFORGE_CONTROLLER_LAUNCHER", raising=False)
    result = b.transact(home, "install", ["fixture-app"], cache="never")
    (Path(result["environment"]) / "spack.lock").write_text("{}")
    original = Path(result["activation"])
    old_adapter = original.with_name("spack-environment.sh")
    old_bytes = old_adapter.read_bytes()
    launcher = tmp_path / "jforge"
    launcher.write_text(f'#!/bin/bash\nshift\nexec "{sys.executable}" -I "$@"\n')
    launcher.chmod(0o700)
    b._executable(home).write_text('print("export FIXTURE_ACTIVATION=ok")\n')
    monkeypatch.setenv("JFORGE_CONTROLLER_LAUNCHER", str(launcher))
    refreshed = Path(environment_path(home))
    assert refreshed == original and old_adapter.read_bytes() == old_bytes
    output = subprocess.check_output(["bash", "-c", 'source "$1" && printf "%s" "$FIXTURE_ACTIVATION"',
                                      "fixture", str(refreshed)], text=True)
    assert output == "ok"


def test_apt_shell_repair_preserves_snapshot_and_selected_python(managed, monkeypatch, tmp_path, capsys):
    from jarvis_forge.package_operations import environment_path

    home, _ = managed
    monkeypatch.setattr("jarvis_forge.apt_profiles.active_home",lambda base:home)
    result = b.transact(home, "install", ["fixture-app"], cache="never")
    original = Path(result["activation"])
    source = original.with_name("modifications.json")
    missing = tmp_path / "old prefix"
    live = tmp_path / "live bin"
    live.mkdir()
    lua_template = {"type": "PrependPath", "name": "LUA_PATH", "value": str(live / "?.lua")}
    source.write_text(json.dumps([
        {"type": "PrependPath", "name": "PATH", "value": str(missing)},
        {"type": "PrependPath", "name": "PATH", "value": str(live)},
        {"type": "SetEnv", "name": "ROOTSYS", "value": str(missing)},
        {"type": "SetEnv", "name": "FONTCONFIG_FILE", "value": str(missing / "fonts.conf")},
        lua_template,
    ]))
    evidence = {file: file.read_bytes() for file in (original, source, original.with_name("spack-environment.sh"))}
    state_path = home.root / "packages.json"
    before = read_json(state_path)
    b._executable(home).write_text(
        "import json, shlex, sys\n"
        "for row in reversed(json.load(open(sys.argv[-1]))):\n"
        "    if row['name'] == 'PATH':\n"
        "        print('export PATH=' + shlex.quote(row['value']) + ':\"$PATH\"')\n"
    )
    monkeypatch.delenv("JFORGE_CONTROLLER_LAUNCHER", raising=False)
    argv = ["--home", str(home.root), "env", "repair", "default", "--json"]
    assert main([*argv, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] == 3 and read_json(state_path) == before
    second_profile = home.root / "profiles/other"
    second_activation = second_profile / "environments/apt/revisions/other/activate.sh"
    second_activation.parent.mkdir(parents=True)
    second_activation.write_text(":\n")
    second_activation.with_name("modifications.json").write_text("[]\n")
    write_json(second_profile / "packages.json", {"activation": str(second_activation), "spack": {"packages": []}})
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["--home", str(home.root), "env", "repair", "--json"]) == 0
    batch = json.loads(capsys.readouterr().out)
    assert {(item["kind"], item["name"]) for item in batch["targets"]} == {("apt", "direct"), ("apt", "other")}
    report = next(item for item in batch["targets"] if item["name"] == "direct")
    selected = read_json(state_path)
    assert {key: value for key, value in selected.items() if key != "activation_repair"} == before
    assert all(file.read_bytes() == content for file, content in evidence.items())
    assert str(original) != report["activation"] == environment_path(home)
    assert lua_template in json.loads(Path(report["activation"]).with_name("modifications.json").read_text())
    output = subprocess.check_output(
        ["bash", "-c", 'export PATH="$2:/usr/bin:/bin"; source "$1" && printf "%s\\n" "$PATH" && command -v python3',
         "fixture", report["activation"], str(Path(sys.executable).parent)],
        text=True,
    ).splitlines()
    assert output == [f"{live}:{Path(sys.executable).parent}:/usr/bin:/bin",
                      str(Path(sys.executable).with_name("python3"))]
    assert main(argv) == 0
    assert not json.loads(capsys.readouterr().out)["changed"]
    assert read_json(state_path) == selected


def test_name_only_environment_pins_installed_gcc_runtime(managed):
    home, calls = managed
    named_layout(home)
    spec = home.root / "pkg/gcc-runtime-11.4.0/.spack/spec.json"
    spec.parent.mkdir(parents=True)
    spec.write_text(json.dumps({"spec": {"nodes": [{
        "name": "gcc-runtime",
        "arch": {"target": {"name": "x86_64_v3"}},
    }]}}))
    b.transact(home, "install", ["fixture-app"], cache="never")
    assert candidate_document(calls)["packages"]["gcc-runtime"]["require"] == ["target=x86_64_v3"]


def test_name_only_environment_uses_generic_target_before_runtime_exists(managed, monkeypatch):
    home, calls = managed
    named_layout(home)
    monkeypatch.setattr(b, "_generic_host_target", lambda home: "x86_64_v3")
    b.transact(home, "install", ["fixture-app"], cache="never")
    assert candidate_document(calls)["packages"]["gcc-runtime"]["require"] == ["target=x86_64_v3"]


def test_multi_instance_store_does_not_pin_gcc_runtime(managed, monkeypatch):
    home, calls = managed
    monkeypatch.setattr(b, "_generic_host_target", lambda home: "x86_64_v3")
    b.transact(home, "install", ["fixture-app"], cache="never")
    assert candidate_document(calls)["packages"]["gcc-runtime"]["require"]==["target=x86_64_v3"]


@pytest.mark.parametrize("conflict_phase", ["plan", "source-plan"])
def test_runtime_conflict_retries_with_installed_spec_and_original_lock(managed, monkeypatch, conflict_phase):
    home, calls = managed
    named_layout(home)
    first = b.transact(home, "install", ["fixture-app"], cache="never")
    original_lock = Path(first["environment"]) / "spack.lock"
    write_json(original_lock, {"roots": [], "concrete_specs": {}})
    original_bytes = original_lock.read_bytes()
    prefix = home.root / "pkg/gcc-runtime-11.4.0"
    spec = prefix / ".spack/spec.json"
    spec.parent.mkdir(parents=True)
    installed = "a" * 32
    write_json(spec, {"spec": {"nodes": [{
        "name": "gcc-runtime", "version": "11.4.0", "hash": installed,
        "arch": {"platform": "linux", "platform_os": "ubuntu22.04", "target": "x86_64_v3"},
    }]}})
    write_json(prefix/'metadata.json',{'kind':'package','name':'gcc-runtime','version':'11.4.0','hash':installed,
            'prefix':str(prefix),'external':False,'installed':True,'node':{}})
    run = b.run

    def conflicting_runtime(home, args, op, label, **kwargs):
        envdir = kwargs["envdir"]
        lock = envdir / "spack.lock"
        if label == "concretize":
            lock.write_text("first plan")
        if label == "concretize-runtime-retry":
            assert lock.read_bytes() == original_bytes
            assert args == ["concretize"]
            document = yaml.safe_load((envdir / "spack.yaml").read_text())["spack"]
            assert document["packages"]["gcc-runtime"]["require"] == [
                "@=11.4.0 platform=linux os=ubuntu22.04 target=x86_64_v3",
            ]
            assert document["packages"]["fixture-other"]["require"] == [
                "platform=linux os=ubuntu22.04 target=x86_64_v3 %c=gcc@=11.4.0",
            ]
            assert document["concretizer"]["reuse"]["from"] == [
                {"type": "local", "exclude": ["python", "python-venv", "^python", "^python-venv"]},
                {"type": "external"},
            ]
            assert document["specs"] == ["fixture-app", "fixture-other"]
            lock.write_text("retry plan")
        if label == "install-cache" and conflict_phase == "source-plan":
            write_json(op / "command-install-cache.json", {"status": "failed", "exit_code": 1})
            raise ForgeError("Cache miss", code=1)
        output = run(home, args, op, label, **kwargs)
        if label in {"plan", "source-plan", "plan-runtime-retry"}:
            plan = json.loads(output)
            runtime = {"name": "gcc-runtime", "hash": installed, "external": False,
                       "installed": True, "prefix": str(prefix), "version":"11.4.0"}
            plan["packages"].append(runtime)
            if label == conflict_phase:
                plan["packages"].append({**runtime, "hash": "b" * 32, "installed": False})
                dependent = next(p for p in plan["packages"] if p["name"] == "fixture-other")
                dependent["node"] = {"dependencies": [
                    {"name": "gcc-runtime", "hash": "b" * 32},
                    {"name": "gcc", "parameters": {"virtuals": ["c"]}},
                ]}
            return json.dumps(plan)
        return output

    monkeypatch.setattr(b, "run", conflicting_runtime)
    result = b.transact(home, "install", ["fixture-other"])
    op = Path(result["path"])
    assert result["state_committed"]
    assert original_lock.read_text() == "retry plan"
    assert (op / "spack-before-runtime-retry.lock").read_text() == "first plan"
    assert (op / f"{conflict_phase}-before-runtime-retry.json").is_file()
    assert [p["hash"] for p in read_json(op / f"{conflict_phase}.json")["packages"]
            if p["name"] == "gcc-runtime"] == [installed]


def test_name_only_layout_blocks_changed_build_before_install(managed, monkeypatch):
    home, calls = managed
    named_layout(home)
    first = b.transact(home, 'install', ['fixture-app'], cache='never')
    old_state = (home.root / 'packages.json').read_bytes()
    installs = len([args for args, kwargs in calls if args[0]=='install'])
    run = b.run
    def changed(home, args, op, label, **kwargs):
        output = run(home,args,op,label,**kwargs)
        if label == 'plan':
            plan = json.loads(output)
            plan['packages'][0].update(hash='another-build', installed=False)
            return json.dumps(plan)
        return output
    monkeypatch.setattr(b,'run',changed)
    with pytest.raises(ForgeError, match='requires confirmation'):
        b.transact(home,'upgrade',cache='never')
    assert (home.root / 'packages.json').read_bytes() == old_state
    assert len([args for args, kwargs in calls if args[0]=='install']) == installs
    assert Path(first['activation']).is_file()


def test_name_only_layout_rejects_duplicate_package_builds(managed, monkeypatch):
    home, calls = managed
    named_layout(home)
    run = b.run
    def duplicate(home,args,op,label,**kwargs):
        output = run(home,args,op,label,**kwargs)
        if label=='plan':
            plan = json.loads(output)
            plan['packages'].append({**plan['packages'][0], 'hash':'different-variant'})
            return json.dumps(plan)
        return output
    monkeypatch.setattr(b,'run',duplicate)
    with pytest.raises(ForgeError,match='multiple instances'):
        b.transact(home,'install',['fixture-app'],cache='never')
    assert not any(args[0]=='install' for args,kwargs in calls)
    assert not (home.root / 'packages.json').exists()


def test_name_only_layout_allows_same_build_reuse(managed):
    home,calls = managed
    named_layout(home)
    first = b.transact(home,'install',['fixture-app'],cache='never')
    second = b.transact(home,'install',['fixture-app'],cache='never')
    assert first['packages'][0]['prefix'] == second['packages'][0]['prefix']
    assert second['state_committed']


@pytest.mark.parametrize("cache", ["auto", "only", "never"])
def test_installation_plan_uses_spack_installer_policy(managed, cache):
    home, calls = managed
    named_layout(home)
    result = b.transact(home, "install", ["fixture-app"], cache=cache)
    expected = "only" if cache == "auto" else cache
    plan_args = next(args for args, _ in calls if "installation-plan" in args)
    assert plan_args[-3:] == ["installation-plan", expected, "[]"]
    assert read_json(Path(result["path"]) / "plan.json")["cache_policy"] == expected
    assert (Path(result["path"]) / "dag.json").is_file()
    install_args = [args for args, _ in calls if args[0] == "install"]
    assert len(install_args) == 1
    assert install_args[0][install_args[0].index("--use-buildcache") + 1] == expected


def test_binary_install_keeps_full_dag_without_rejecting_unused_builds(managed, monkeypatch):
    home, calls = managed
    named_layout(home)
    run = b.run

    def historical(home, args, op, label, **kwargs):
        output = run(home, args, op, label, **kwargs)
        if label == "dag":
            data = json.loads(output)
            data["packages"].append({**data["packages"][0], "hash": "historical-build"})
            return json.dumps(data)
        return output

    monkeypatch.setattr(b, "run", historical)
    result = b.transact(home, "install", ["fixture-app"])
    directory = Path(result["path"])
    assert len(read_json(directory / "dag.json")["packages"]) == 3
    assert len(read_json(directory / "plan.json")["packages"]) == 2
    assert result["state_committed"]


@pytest.mark.parametrize("conflict", [None, "duplicate", "occupied"])
def test_auto_cache_failure_validates_source_plan_before_fallback(managed, monkeypatch, conflict):
    home, calls = managed
    named_layout(home)
    first = b.transact(home, "install", ["fixture-app"], cache="never")
    before = (home.root / "packages.json").read_bytes()
    calls.clear()
    run = b.run

    def cache_miss(home, args, op, label, **kwargs):
        output = run(home, args, op, label, **kwargs)
        if label == "install-cache":
            write_json(op / "command-install-cache.json", {"status": "failed", "exit_code": 1})
            raise ForgeError("fixture cache miss", code=1)
        if label == "source-plan":
            data = json.loads(output)
            if conflict == "duplicate":
                data["packages"].append({**data["packages"][0], "hash": "other-build"})
            elif conflict == "occupied":
                data["packages"][0].update(hash="other-build", installed=False)
            return json.dumps(data)
        return output

    monkeypatch.setattr(b, "run", cache_miss)
    if conflict:
        with pytest.raises(ForgeError, match="multiple instances|would replace the active package"):
            b.transact(home, "install", ["fixture-app"])
        assert (home.root / "packages.json").read_bytes() == before
        assert Path(first["activation"]).is_file()
    else:
        result = b.transact(home, "install", ["fixture-app"])
        assert result["state_committed"]
        assert (Path(result["path"]) / "source-plan.json").is_file()
    policies = [args[args.index("--use-buildcache") + 1]
                for args, _ in calls if args[0] == "install"]
    # Conflicts fail validation before another install. A clean plan whose
    # packages are already installed does not start one either.
    assert policies == ["only"]
    assert any(
        args[-4:] == ["installation-plan", "auto", "[]", "omit-cached-build-deps"]
        for args, _ in calls
    )


def test_source_fallback_installs_binaries_before_source_builds(managed, monkeypatch):
    home, calls = managed
    named_layout(home)
    run = b.run

    def cache_miss(home, args, op, label, **kwargs):
        output = run(home, args, op, label, **kwargs)
        if label == "install-cache":
            write_json(op / "command-install-cache.json", {"status": "failed", "exit_code": 1})
            raise ForgeError("fixture cache miss", code=1)
        if label == "source-plan":
            data = json.loads(output)
            for package in data["packages"]:
                package["cached"] = package["name"] == "fixture-lib"
            return json.dumps(data)
        return output

    monkeypatch.setattr(b, "run", cache_miss)
    result = b.transact(home, "install", ["fixture-app"])
    assert result["state_committed"]
    installs = [args for args, _ in calls if args[0] == "install"]
    assert [item[item.index("--use-buildcache") + 1] for item in installs] == ["only", "only", "auto"]
    assert "/hash-fixture-lib" in installs[1]
    assert "/hash-fixture-app" not in installs[1]
    assert installs[2][-1:] == ["/hash-fixture-app"]
    assert "/hash-fixture-lib" not in installs[2]


@pytest.mark.parametrize("phase", ["install-cache", "install-binaries"])
@pytest.mark.parametrize("diagnostic", ["gpg: Can't check signature: No public key",
                                        "[GNUPG:] BADSIG ABCDEF public cache",
                                        "Signature verification failed for archive"])
def test_cache_trust_failure_never_falls_back_to_source(managed, monkeypatch, phase, diagnostic):
    home, calls = managed
    named_layout(home)
    run = b.run
    def failure(home, args, op, label, **kwargs):
        output = run(home, args, op, label, **kwargs)
        if label == "source-plan":
            plan = json.loads(output)
            for package in plan["packages"]:
                package["cached"] = True
            return json.dumps(plan)
        if label == phase or (phase == "install-binaries" and label == "install-cache"):
            write_json(op / f"command-{label}.json", {"status": "failed", "exit_code": 3})
            if label == phase:
                (op / f"command-{label}.stderr.log").write_text(diagnostic + "\n" + "installer wrapper\n" * 100)
            raise ForgeError("Expected InstallError to include the associated package", code=1)
        return output
    monkeypatch.setattr(b, "run", failure)
    with pytest.raises(ForgeError, match="Expected InstallError") as failed:
        b.transact(home, "install", ["fixture-app"])
    assert "trust verification failed" in failed.value.hint
    installs = [args for args, _ in calls if args[0] == "install"]
    assert all(args[args.index("--use-buildcache") + 1] == "only" for args in installs)
    assert not (home.root / "packages.json").exists()


def test_official_key_import_failure_is_not_a_source_fallback(managed, monkeypatch):
    home, calls = managed
    (b.root(home) / "config/mirrors.yaml").write_text("mirrors: {spack-public-binaries: 'https://example.invalid'}\n")
    run = b.run
    def failure(home, args, op, label, **kwargs):
        if label == "official-cache-keys":
            raise ForgeError("key import failed", code=1)
        return run(home, args, op, label, **kwargs)
    monkeypatch.setattr(b, "run", failure)
    with pytest.raises(ForgeError, match="key import failed") as failed:
        b.transact(home, "install", ["fixture-app"])
    assert "trusted binary-cache keys" in failed.value.hint
    assert not any(args[0] == "install" for args, _ in calls)
    assert not b.settings(home).get("official_cache_keys_ready")


def test_successful_key_command_without_keys_cannot_mark_trust_ready(managed, monkeypatch, tmp_path):
    home, _ = managed
    (b.root(home) / "config/mirrors.yaml").write_text("mirrors: {spack-public-binaries: 'https://example.invalid'}\n")
    monkeypatch.setattr(b, "run", lambda *args, **kwargs: '{"fingerprints": []}')
    with pytest.raises(ForgeError, match="no signing keys"):
        b._cache_keys(home, tmp_path, None, None)
    assert not b.settings(home).get("official_cache_keys_ready")


def test_binary_remainder_failure_does_not_start_source_build(managed, monkeypatch):
    home, calls = managed
    named_layout(home)
    run = b.run

    def cache_miss(home, args, op, label, **kwargs):
        output = run(home, args, op, label, **kwargs)
        if label == "install-cache":
            write_json(op / "command-install-cache.json", {"status": "failed", "exit_code": 1})
            raise ForgeError("fixture cache miss", code=1)
        if label == "source-plan":
            data = json.loads(output)
            for package in data["packages"]:
                package["cached"] = True
            return json.dumps(data)
        if label == "install-binaries":
            raise ForgeError("binary remainder failed", code=1)
        return output

    monkeypatch.setattr(b, "run", cache_miss)
    with pytest.raises(ForgeError, match="binary remainder failed"):
        b.transact(home, "install", ["fixture-app"])
    installs = [args for args, _ in calls if args[0] == "install"]
    assert [item[item.index("--use-buildcache") + 1] for item in installs] == ["only", "only"]
    assert not (home.root / "packages.json").exists()


@pytest.mark.parametrize("invalid_retry", [None, "occupied", "python", "target", "deprecated"])
def test_unavailable_indexed_binary_reconcretizes_for_source(managed, monkeypatch, invalid_retry):
    home, calls = managed
    named_layout(home)
    first = b.transact(home, "install", ["fixture-existing"], cache="never")
    original_lock = Path(first["environment"]) / "spack.lock"
    write_json(original_lock, {"roots": [], "concrete_specs": {}})
    original_bytes = original_lock.read_bytes()
    before = (home.root / "packages.json").read_bytes()
    calls.clear()
    run = b.run

    def stale_index(home, args, op, label, **kwargs):
        envdir = kwargs["envdir"]
        lock = envdir / "spack.lock"
        if label == "concretize":
            lock.write_text("binary lock")
        if label == "concretize-cache-retry":
            assert yaml.safe_load((envdir / ".jforge-config/config.yaml").read_text())["config"]["deprecated"] is True
            assert lock.read_bytes() == original_bytes
            assert args == ["concretize"]
            document = yaml.safe_load((envdir / "spack.yaml").read_text())["spack"]
            assert document["specs"] == ["fixture-existing", "fixture-app", "fixture-source"]
            assert [item["type"] for item in document["concretizer"]["reuse"]["from"]] == [
                "local", "external",
            ]
            lock.write_text("source lock")
        output = run(home, args, op, label, **kwargs)
        if invalid_retry == "deprecated" and label == "dag-cache-retry":
            dag = json.loads(output)
            for package in dag["packages"]:
                if package["name"] == "fixture-lib":
                    package["deprecated"] = True
            return json.dumps(dag)
        if invalid_retry == "target" and label in {"dag", "dag-cache-retry"}:
            dag = json.loads(output)
            for package in dag["packages"]:
                target = "x86_64_v3" if label == "dag-cache-retry" and package["name"] == "fixture-lib" else "x86_64"
                package["node"] = {"arch": {"target": target}}
            return json.dumps(dag)
        if label in {"install-cache", "install-binaries"}:
            if label == "install-binaries":
                assert args[-2:] == ["/hash-fixture-app", "/hash-fixture-lib"]
                partial=home.root / "pkg/fixture-lib-1.0";partial.mkdir(parents=True,exist_ok=True)
                write_json(partial/'metadata.json',{'kind':'package','name':'fixture-lib','version':'1.0','hash':'hash-fixture-lib',
                    'prefix':str(partial),'external':False,'installed':True,'node':{}})
            write_json(op / f"command-{label}.json", {"status": "failed", "exit_code": 3})
            raise ForgeError("fixture cache miss", code=1)
        if label in {"source-plan", "plan-cache-retry", "installed"}:
            plan = json.loads(output)
            packages = {p["name"]: p for p in plan["packages"]}
            if label == "source-plan":
                packages["fixture-app"]["cached"] = True
                packages["fixture-lib"]["cached"] = True
            else:
                packages["fixture-app"]["hash"] = "source-fixture-app"
            if label == "plan-cache-retry":
                assert args[-3:] == ["installation-plan", "never", "[]"]
                assert packages["fixture-lib"]["installed"]
                if invalid_retry == "occupied":
                    packages["fixture-existing"].update(hash="other-build", installed=False)
                if invalid_retry == "python":
                    plan["packages"].append({**packages["fixture-lib"], "name": "python"})
            return json.dumps(plan)
        if label == "install-source-retry":
            assert args[-2:] == ["--use-buildcache", "never"]
            assert lock.read_text() == "source lock"
            assert read_json(op / "source-retry-plan.json")["cache_policy"] == "never"
        return output

    monkeypatch.setattr(b, "run", stale_index)
    if invalid_retry:
        with pytest.raises(ForgeError, match="would replace the active package|requires the external Python|requires target=x86_64|unapproved deprecated versions"):
            b.transact(home, "install", ["fixture-app", "fixture-source"],
                       target="x86_64" if invalid_retry == "target" else None,
                       deprecated_versions={"fixture-app": "1.0"})
        assert (home.root / "packages.json").read_bytes() == before
    else:
        result = b.transact(home, "install", ["fixture-app", "fixture-source"], deprecated_versions={"fixture-app": "1.0"})
        op = Path(result["path"])
        assert result["state_committed"]
        assert Path(result["lockfile"]).read_text() == "source lock"
        assert (op / "spack-before-cache-retry.lock").read_text() == "binary lock"
        assert read_json(op / "source-plan.json")["cache_policy"] == "auto"
        assert {p["name"]: p["hash"] for p in result["packages"]}["fixture-app"] == "source-fixture-app"
    assert original_lock.read_bytes() == (original_bytes if invalid_retry else b"source lock")
    assert (home.root/"pkg/fixture-existing-1.0").is_dir()
    assert [args[args.index("--use-buildcache") + 1] for args, _ in calls if args[0] == "install"] == (
        ["only", "only"] if invalid_retry else ["only", "only", "never"]
    )


def test_pending_install_hashes_reject_option_like_values():
    with pytest.raises(ForgeError, match="hash"):
        b._pending_install_hashes(
            {"packages": [{"name": "gcc", "hash": "--overwrite", "external": False}]}
        )


@pytest.mark.parametrize(
    ("policy", "external", "installed", "cached", "overwrite", "expected"),
    [
        ("only", False, False, False, False, False),
        ("only", False, False, True, False, False),
        ("never", False, False, True, False, True),
        ("never", False, True, False, False, False),
        ("never", False, True, False, True, True),
        ("auto", False, False, True, False, False),
        ("auto", False, False, False, False, True),
        ("auto", False, True, False, False, False),
        ("auto", False, False, True, True, True),
        ("auto", True, False, False, False, False),
    ],
)
def test_cached_specs_do_not_require_their_build_tools(
    policy, external, installed, cached, overwrite, expected
):
    from jarvis_forge.spack_bridge import include_build_dependencies

    assert include_build_dependencies(
        policy, external=external, installed=installed, cached=cached, overwrite=overwrite
    ) is expected


@pytest.mark.parametrize("status,exit_code", [("timeout", -15), ("interrupted", -2), ("failed", None), ("failed", -15)])
@pytest.mark.parametrize("phase", ["install-cache", "install-binaries"])
def test_auto_does_not_retry_timeout_interruption_or_launch_failure(managed, monkeypatch, status, exit_code, phase):
    home, calls = managed
    named_layout(home)
    run = b.run

    def fail(home, args, op, label, **kwargs):
        output = run(home, args, op, label, **kwargs)
        if label == phase:
            write_json(op / f"command-{label}.json", {"status": status, "exit_code": exit_code})
            raise ForgeError("fixture stopped", code=1)
        if label == "install-cache":
            write_json(op / "command-install-cache.json", {"status": "failed", "exit_code": 1})
            raise ForgeError("fixture cache miss", code=1)
        if label == "source-plan":
            plan = json.loads(output)
            for package in plan["packages"]:
                package["cached"] = True
            return json.dumps(plan)
        return output

    monkeypatch.setattr(b, "run", fail)
    with pytest.raises(ForgeError, match="fixture stopped"):
        b.transact(home, "install", ["fixture-app"])
    assert len([args for args, _ in calls if args[0] == "install"]) == (
        1 if phase == "install-cache" else 2
    )
    assert not (home.root / "packages.json").exists()


def test_reinstall_plan_marks_requested_overwrites(managed):
    home, calls = managed
    named_layout(home)
    b.transact(home, "install", ["fixture-app"], cache="never")
    calls.clear()
    b.transact(home, "reinstall", ["fixture-app"], cache="never",confirm=lambda plan:None)
    args = next(args for args, _ in calls if "installation-plan" in args)
    assert json.loads(args[-1]) == ["fixture-app"]


def test_cache_only_failure_does_not_fall_back_to_source(managed, monkeypatch):
    home, calls = managed
    named_layout(home)
    (home.root / "fail").touch()
    with pytest.raises(ForgeError, match="fixture install failed"):
        b.transact(home, "install", ["fixture-app"], cache="only")
    assert len([args for args, _ in calls if args[0] == "install"]) == 1
    assert not (home.root / "packages.json").exists()


def test_check_reports_conditional_source_fallback_without_installing(managed):
    home, calls = managed
    named_layout(home)
    result = b.transact(home, "check", ["fixture-app"])
    assert result["source_fallback_requires_validation"]
    assert "Binary-only" in result["note"]
    assert not any(args[0] == "install" for args, _ in calls)
    assert not (home.root / "packages.json").exists()
    empty = b.transact(home, "check")
    assert not empty["source_fallback_requires_validation"]
    assert "note" not in empty


def test_failure_keeps_active_state_and_archives_candidate(managed):
    home, calls = managed
    first = b.transact(home, "install", ["fixture-app"], cache="never")
    before = (home.root / "packages.json").read_bytes()
    (home.root / "fail").touch()
    with pytest.raises(ForgeError, match="fixture install failed"):
        b.transact(home, "install", ["other"], cache="never")
    assert (home.root / "packages.json").read_bytes() == before
    assert Path(first["activation"]).is_file()
    failed = [
        p
        for p in (home.root / "operations").glob("*/result.json")
        if read_json(p)["status"] == "failed"
    ]
    assert len(failed) == 1
    assert (failed[0].parent / "candidate-environment/spack.yaml").is_file()
    assert not (b.root(home)/"environments").exists()


def test_remove_deletes_requested_prefix_but_keeps_automatic_dependencies(managed):
    home,calls=managed
    first=b.transact(home,'install',['fixture-app'],cache='never')
    result=b.transact(home,'remove',['fixture-app'],confirm=lambda plan:None)
    assert result['packages']==[] and not result['store_retained']
    assert not (home.root/'pkg/fixture-app-1.0').exists()
    assert (home.root/'pkg/fixture-lib-1.0').is_dir()
    assert len([args for args,_ in calls if args[0]=='install'])==1
    assert Path(result['history_path'],'spack.lock').is_file()


def test_check_does_not_install_publish_or_register_gc_root(managed):
    home, calls = managed
    result = b.transact(home, "check", ["fixture-app"])
    assert not result["builds_executed"] and not result["state_committed"]
    assert not (home.root / "packages.json").exists()
    assert not (b.root(home)/"environments").exists()
    assert not any(a[0] == "install" for a, k in calls)
    assert Path(result["plan"]).is_file()


def test_upgrade_refreshes_solver_and_frozen_config_survives(managed):
    home, calls = managed
    first = b.transact(home, "install", ["fixture-app"], cache="never")
    original = (Path(first["environment"]) / ".jforge-config/repos.yaml").read_text()
    (b.root(home) / "config/repos.yaml").write_text("repos: {changed: somewhere}\n")
    result = b.transact(home, "upgrade", cache="never")
    assert any(a == ["concretize", "--fresh", "--force"] for a, k in calls)
    assert yaml.safe_load((Path(first["environment"])/".jforge-config/repos.yaml").read_text())["repos"]["changed"]=="somewhere"
    assert result["state_committed"]


def test_autoremove_without_packages_does_not_run_native_gc(managed):
    home,calls=managed
    preview=b.autoremove(home,dry_run=True)
    assert preview['unused']==[] and calls==[]


def test_catalog_never_executes_spack(managed, monkeypatch):
    home, calls = managed
    write_json(b.root(home) / "catalog.json", {"packages": ["gsl", "root", "sqlite"]})
    monkeypatch.setattr(b, "run", lambda *a, **k: pytest.fail("list invoked Spack"))
    assert [r["name"] for r in b.catalog(home, query="sl")] == ["gsl"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"add": "bad", "url": "http://bad"},
        {"add": "spack-public-binaries", "url": "https://bad"},
        {"url": "https://example.com"},
        {"trust_key": "/absent/signing-key"},
    ],
)
def test_invalid_mirror_input_never_bootstraps(tmp_path, monkeypatch, kwargs):
    home = ForgeHome(tmp_path / "absent")
    monkeypatch.setattr(
        b, "bootstrap", lambda *a, **k: pytest.fail("invalid input bootstrapped")
    )
    with pytest.raises(ForgeError):
        b.sources(home, **kwargs)
    assert not home.root.exists()


def test_failed_switch_preserves_selection(tmp_path, monkeypatch):
    home = ForgeHome(tmp_path / "forge")
    home.initialize()
    write_json(home.root / "apt/selection.json", {"schema_version": 1, "id": "legacy"})

    def fail(*a, **k):
        raise ForgeError("cannot bootstrap")

    monkeypatch.setattr(b, "bootstrap", fail)
    with pytest.raises(ForgeError):
        switch(home, "spack")
    assert read_json(home.root / "apt/selection.json")["id"] == "legacy"


def test_install_dry_run_json_command_name(managed, capsys, monkeypatch):
    home, calls = managed
    from jarvis_forge import apt_cli
    monkeypatch.setattr(apt_cli,'active_home',lambda base:home)
    monkeypatch.setattr(apt_cli,'validate_active',lambda home:None)
    monkeypatch.setattr(apt_cli,'_ready',lambda ctx:home)
    monkeypatch.setattr('jarvis_forge.unified_profiles.record',lambda home:{'id':'fixture','backend':'spack','stage':str(home.root/'stage')})
    monkeypatch.setattr(b,'validate_active',lambda home:None,raising=False)
    monkeypatch.setattr('jarvis_forge.apt_profiles.validate_active',lambda home:None)
    monkeypatch.setattr('jarvis_forge.toolchains.binding',lambda home:None)
    assert (
        main(
            [
                "--home",
                str(home.root),
                "apt",
                "install",
                "gsl>=2.8",
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["command"] == "apt install"


def test_changing_root_version_requests_native_reconcretization(managed):
    home, calls = managed
    b.transact(home, "install", ["fixture-app@1.0"], cache="never")
    b.transact(home, "install", ["fixture-app@2.0"], cache="never")
    assert any(a == ["concretize", "--force"] for a, k in calls)


def test_reinstall_overwrites_only_requested_specs(managed):
    home, calls = managed
    b.transact(home, "install", ["fixture-app", "other"], cache="never")
    b.transact(home, "reinstall", ["fixture-app"], cache="never",confirm=lambda plan:None)
    argv = [a for a, k in calls if a[0] == "install"][-1]
    assert argv[-3:] == ["--overwrite", "-y", "fixture-app"]


def test_empty_check_still_archives_a_plan(managed):
    home, calls = managed
    result = b.transact(home, "check")
    assert Path(result["plan"]).is_file()
    assert Path(result["lockfile"]).is_file()


def test_activation_cleans_inherited_spack_store_paths(managed, tmp_path):
    from jarvis_forge.shell_activation import activation

    home, calls = managed
    script = tmp_path / "activate.sh"
    script.write_text(activation(home, []))
    old = home.root / "spack/store/platform/old/bin"
    result = subprocess.run(
        [
            "bash",
            "-c",
            'export PATH="$2:/usr/bin:/bin"; source "$1"; printf "%s" "$PATH"',
            "bash",
            str(script),
            str(old),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == "/usr/bin:/bin"


def test_recipe_update_rolls_back_policy_and_catalog_on_native_failure(
    managed, monkeypatch
):
    from jarvis_forge import recipe_releases, downloads

    home, calls = managed
    write_json(b.root(home) / "catalog.json", {"packages": ["working"]})
    paths = [
        b.root(home) / "config/repos.yaml",
        b.root(home) / "catalog.json",
        home.root / "spack/recipes.json",
    ]
    before = {p: p.read_bytes() for p in paths}
    staged = b.root(home) / "repositories/staged/spack_repo/jforge"
    staged.mkdir(parents=True)
    (staged / "repo.yaml").write_text("repo: {namespace: jforge, api: v2.2}\n")
    monkeypatch.setattr(
        recipe_releases,
        "prepare",
        lambda *a: {"version": "next", "repository": str(staged)},
    )

    def fetch(url, target, logs):
        target.write_bytes(
            b'{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}'
            if "api.github.com" in url
            else b"archive"
        )

    monkeypatch.setattr(downloads, "fetch", fetch)
    monkeypatch.setattr(b, "_unpack", lambda *a: None)

    def refresh(*args):
        write_json(b.root(home) / "catalog.json", {"packages": ["broken"]})
        raise ForgeError("native recipe load failed")

    monkeypatch.setattr(b, "_refresh_catalog", refresh)
    with pytest.raises(ForgeError, match="native recipe load failed"):
        b.update(home)
    assert all(p.read_bytes() == content for p, content in before.items())


def test_update_refreshes_extension_recipes_without_rebuilding_packages(managed, monkeypatch):
    from jarvis_forge import recipe_releases, downloads

    home, calls = managed
    b.transact(home, "install", ["fixture-app"], cache="never")
    state_before = (home.root / "packages.json").read_bytes()
    staged = b.root(home) / "repositories/new-release/spack_repo/jforge"
    staged.mkdir(parents=True)
    (staged / "repo.yaml").write_text("repo: {namespace: jforge, api: v2.2}\n")
    refreshed = []

    def prepare(selected, operation):
        refreshed.append(selected.root)
        return {"version": "independent-r2", "repository": str(staged), "index_url": recipe_releases.INDEX_URL}

    def fetch(url, target, logs):
        target.write_bytes(b'{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}' if "api.github.com" in url else b"archive")

    monkeypatch.setattr(recipe_releases, "prepare", prepare)
    monkeypatch.setattr(downloads, "fetch", fetch)
    monkeypatch.setattr(b, "_unpack", lambda *args: None)
    monkeypatch.setattr(b, "_refresh_catalog", lambda *args: ["example", "neofetch"])
    result = b.update(home)
    assert refreshed == [home.root]
    assert result["recipe_release"] == "independent-r2"
    assert read_json(home.root / "spack/recipes.json")["index_url"] == recipe_releases.INDEX_URL
    assert yaml.safe_load((b.root(home) / "config/repos.yaml").read_text())["repos"]["jforge"] == str(staged)
    assert (home.root / "packages.json").read_bytes() == state_before
    assert len([args for args, kwargs in calls if args[0] == "install"]) == 1


def test_eigen_activation_exports_legacy_header_hints(managed):
    home, calls = managed
    b.transact(home,'install',['eigen'],cache='never')
    include = home.root / 'pkg/eigen-1.0/include/eigen3'
    (include / 'Eigen').mkdir(parents=True)
    (include / 'Eigen/Core').write_text('// fixture header\n')
    result = b.transact(home, 'install', ['eigen'], cache='never')
    snapshot = read_json(Path(result['activation']).parent / 'snapshot.json')
    hints = {m['name']:m.get('value') for m in snapshot['modifications']}
    assert hints['EIGEN3_INCLUDE_DIR'] == str(include)
    assert hints['EIGEN3_ROOT'] == str(include.parent.parent)
    text = Path(result['activation']).read_text()
    assert '_JFORGE_APT_HAD_EIGEN3_INCLUDE_DIR' in text
    assert '_JFORGE_APT_HAD_EIGEN3_ROOT' in text


@pytest.mark.parametrize('reject_optional', [False, True])
@pytest.mark.parametrize('cache', ['never', 'auto'])
def test_build_tool_reuse_is_applied_in_native_transactions_and_cache_fallback(managed, monkeypatch, cache, reject_optional):
    from jarvis_forge import toolchains, unified_profiles
    from jarvis_forge.storage import digest
    home, calls = managed
    named_layout(home)
    monkeypatch.setattr(unified_profiles, 'record', lambda h: {'backend': 'spack', 'stage': str(home.root/'stage')} if h.root == home.root else None)
    monkeypatch.setattr(unified_profiles, 'refresh_activation', lambda *a: None)
    monkeypatch.setattr(unified_profiles, 'sync_definition', lambda *a: None)
    monkeypatch.setattr('jarvis_forge.apt_profiles.validate_active', lambda *a, **k: None)
    monkeypatch.setattr(toolchains, 'binding', lambda h: {'version':'13.3.0','prefix':'/compiler',
                                                        'drivers':{'CC':'/compiler/bin/gcc','CXX':'/compiler/bin/g++','FC':'/compiler/bin/gfortran'},'tools':{}})
    monkeypatch.setattr(toolchains, 'validate_plan', lambda *a: None)
    first = b.transact(home, "install", ["fixture-existing@1.0"], cache="never")
    previous = Path(first["environment"])
    write_json(previous / "spack.lock", {"roots": [], "concrete_specs": {}})
    committed_bytes = (previous / "spack.lock").read_bytes()
    # Simulate a previous transaction that retained a historical build-only reference.
    write_json(previous / "build-tool-reuse.json", {"selected": [{"external_hashes": ["historical-tool"]}]})
    (home.root/'tools/pkg/.spack-db').mkdir(parents=True)
    source = home.root/'tools/pkg/fixture-lib-1.0';source.mkdir()
    executable = source/'tool';executable.write_text('retained build tool')
    run = b.run
    selected = {'name':'fixture-lib','version':'1.0','prefix':str(source),'source_hash':'old-tool',
                'target_hash':'hash-fixture-lib','spec':'fixture-lib@=1.0','parameters':{},
                'checks':{str(executable):digest(executable)},'runtime_prefixes':[str(source)]}
    labels=[]
    def engine(home,args,op,label,**kwargs):
        labels.append(label)
        if label.startswith("concretize"):
            lock = kwargs["envdir"] / "spack.lock"
            assert lock.read_bytes() == committed_bytes
            assert "historical-tool" in kwargs["planning"]["historical_tool_hashes"]
            assert "--force" not in args
            write_json(lock, {"roots": [], "concrete_specs": {}})
            if reject_optional and label.startswith("concretize-build-tools-") and "fallback" not in label:
                write_json(op / f"command-{label}.json", {"status": "failed", "exit_code": 1})
                raise ForgeError("fixture optional tool cannot be used")
        if label.startswith('build-tool-candidates'):
            return json.dumps({'selected':[selected], 'rejected':[], 'unsafe_existing':[]})
        if cache=='auto' and label=='install-cache':
            write_json(op/'command-install-cache.json',{'status':'failed','exit_code':1})
            raise ForgeError('fixture cache miss')
        if cache == 'auto' and label.startswith('plan-build-tools-'):
            assert args[-1] == 'omit-cached-build-deps'
        value=run(home,args,op,label,**kwargs)
        if args[0]=='python' and len(args)>2 and args[2] in {'snapshot','installation-plan','installed'}:
            doc=json.loads(value)
            rules=yaml.safe_load((kwargs['envdir']/'.jforge-config/packages.yaml').read_text())['packages']
            borrowed=rules.get('fixture-lib',{}).get('buildable') is False
            for row in doc['packages']:
                if row['name']=='fixture-app':
                    row['node']={'dependencies':[{'name':'fixture-lib','hash':'hash-fixture-lib',
                                                 'parameters':{'deptypes':['build'],'virtuals':[]}}]}
                if row['name']=='fixture-lib' and borrowed:
                    row.update(external=True,installed=True,prefix=str(source),node={'parameters':{}})
            return json.dumps(doc)
        return value
    monkeypatch.setattr(b,'run',engine)
    result=b.transact(home,'install',['fixture-app'],cache=cache)
    assert result['state_committed']
    tool=next(p for p in result['packages'] if p['name']=='fixture-lib')
    assert result["changes"]["rebuild"] == []
    assert "fixture-existing@1.0" in result["roots"]
    assert any(label.startswith('concretize-build-tools-') for label in labels)
    assert executable.read_text()=='retained build tool'
    if reject_optional:
        assert not tool["external"]
        assert any("build-tools-fallback" in label for label in labels)
        return
    assert tool['external'] and tool['prefix']==str(source)
    assert read_json(home.root/'spack/build-tool-reuse.json')['selected']
    # A later request starts without treating the old optional external as a
    # default provider; its new graph must establish eligibility again.
    op=home.root/'next-operation';op.mkdir()
    candidate=b._candidate(home,op,['fixture-lib'],result['environment'])
    assert not (candidate/'spack.lock').exists()
    reuse=yaml.safe_load((candidate/'spack.yaml').read_text())['spack']['concretizer']['reuse']
    assert all('/hash-fixture-lib' in source.get('exclude', [])
               for source in reuse['from'] if source['type'] != 'external')
    assert not next(source for source in reuse['from'] if source['type'] == 'external').get('exclude')
