"""Built-in profiles own their tools, packages, apps and activation."""

from pathlib import Path
import json
import os
import sys

import pytest
import yaml

from jarvis_forge import unified_profiles as profiles, apt_profiles, spack_backend
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeHome, ForgeError, write_json, read_json


@pytest.fixture
def model(tmp_path,monkeypatch):
    base=ForgeHome(tmp_path/'forge');base.initialize()
    calls=[]
    monkeypatch.setattr(profiles,'host',lambda:{'platform':'linux','system':'ubuntu','version':'24.04','machine':'x86_64','libc':'glibc 2.39'})
    monkeypatch.setenv('TMPDIR',str(tmp_path))
    monkeypatch.setenv('XDG_CONFIG_HOME',str(tmp_path/'preferences'))
    from jarvis_forge import toolchains
    monkeypatch.setattr(toolchains,'_verify',lambda value:value)
    def prepare(base,profile,**kwargs):
        name=profile.root.name
        path=profile.root/'tools'
        if (path/'metadata.json').is_file():return read_json(path/'metadata.json')
        calls.append(name)
        path.mkdir(parents=True)
        script=path/'activate.sh'
        record={'schema_version':3,'kind':'tool-suite','id':name,'preset':kwargs.get('preset') or name,
                'revision':1,'backend':'spack','host':profiles.host(),'target':'x86_64' if profiles.host()['machine']=='x86_64' else 'aarch64',
                'status':'ready','activation':str(script),'toolchain':{'id':name,'drivers':{'CC':'/usr/bin/cc','CXX':'/usr/bin/c++'},
                    'tools':{},'version':'13.3.0','prefix':str(path/'pkg/gcc-13.3.0'),'target':'x86_64'}}
        from jarvis_forge.profile_entry import tools_text
        script.write_text(tools_text(record))
        write_json(path/'metadata.json',record)
        return record
    monkeypatch.setattr(profiles,'_prepare_tools',prepare)
    def bootstrap(home,**kwargs):
        runtime=home.root/'spack/runtime';runtime.mkdir(parents=True)
        (runtime/'activate.sh').write_text(':\n')
        (home.root/'spack/spack.yaml').write_text('spack: {specs: []}\n')
        write_json(home.root/'spack/backend.json',{'schema_version':1,'backend':'spack','python':profiles._python()})
        write_json(home.root/'packages.json',{'activation':str(runtime/'activate.sh'),'backend':'spack',
                    'spack':{'roots':[],'packages':[],'activation':str(runtime/'activate.sh'),'environment':str(home.root/'spack')}})
    monkeypatch.setattr(spack_backend,'bootstrap',bootstrap)
    monkeypatch.setattr(spack_backend,'_executable',lambda home:Path(sys.executable))
    return base,calls


def test_profiles_have_independent_tools_state_and_scripts(model):
    base,calls=model
    first=profiles.create(base,'ubuntu24')
    second=profiles.create(base,'ubuntu26')
    assert calls==['ubuntu24','ubuntu26']
    assert first['preset']=='ubuntu24' and second['preset']=='ubuntu26'
    for name in ('ubuntu24','ubuntu26'):
        scope=base.root/'profiles'/name
        assert (scope/'metadata.json').is_file() and (scope/'activate.sh').is_file()
        assert (scope/'spack/spack.yaml').is_file()
        assert not (scope/'apt').exists()
        assert str(scope/'tools/activate.sh') in (scope/'activate.sh').read_text()
    assert first["selected"] is True and "next" not in first
    assert profiles.selection(base)["id"] == "ubuntu24"
    again = profiles.create(base, "ubuntu26")
    assert again["selected"] is False and again["next"] == "jforge profile use ubuntu26"
    assert profiles.selection(base)["id"] == "ubuntu24"
    profiles.set_default(base,'ubuntu24')
    assert apt_profiles.active_home(base).root==base.root/'profiles/ubuntu24'
    assert list(read_json(base.root/'profiles/selection.json')['hosts'].values())[0]['id']=='ubuntu24'
    assert not (base.root/'apt/selection.json').exists()


def test_only_builtin_names_are_created_and_repeated_create_reuses(model):
    base,calls=model
    first=profiles.create(base,'ubuntu24')
    again=profiles.create(base,'ubuntu24')
    assert again['id']==first['id'] and calls==['ubuntu24']
    with pytest.raises(ForgeError,match='Unknown built-in'):profiles.create(base,'cbs')
    assert not (base.root/'platforms').exists()


def test_host_compatibility_uses_arch_glibc_and_target_not_hostname(monkeypatch):
    host={'platform':'linux','system':'ubuntu','version':'24.04','machine':'x86_64','libc':'glibc 2.35'}
    record={'id':'ubuntu24','preset':'ubuntu24','host':host,'target':'x86_64'}
    profiles.compatible(record,{**host,'system':'rocky','version':'9','libc':'glibc 2.36'})
    with pytest.raises(ForgeError,match='glibc'):profiles.compatible(record,{**host,'libc':'glibc 2.34'})
    with pytest.raises(ForgeError,match='requires'):profiles.compatible(record,{**host,'machine':'aarch64'})
    monkeypatch.setattr(profiles,'_target',lambda current,target:(_ for _ in ()).throw(ForgeError('CPU unavailable')))
    with pytest.raises(ForgeError,match='CPU unavailable'):profiles.compatible(record,host)


def test_broken_backend_never_falls_back_and_default_is_preserved(model):
    base,_=model
    profiles.create(base,'ubuntu24');profiles.set_default(base,'ubuntu24')
    pointer=(base.root/'profiles/selection.json').read_bytes()
    scope=apt_profiles.active_home(base)
    (scope.root/'spack/backend.json').unlink()
    with pytest.raises(ForgeError,match='incomplete'):apt_profiles.ensure_active(base)
    assert (base.root/'profiles/selection.json').read_bytes()==pointer
    assert not (base.root/'profiles/spack-default').exists()


def test_old_layout_is_refused_without_modification(tmp_path):
    base=ForgeHome(tmp_path/'old')
    write_json(base.root/'apt/selection.json',{'id':'spack-default'})
    before=list(base.root.rglob('*'))
    with pytest.raises(ForgeError,match='Unsupported profile layout'):apt_profiles.active_home(base)
    assert list(base.root.rglob('*'))==before


def test_check_and_list_are_read_only_without_automatic_gcc_bootstrap(tmp_path,monkeypatch,capsys):
    base=tmp_path/'absent'
    monkeypatch.setattr(profiles,'_prerequisites',lambda *args,**kwargs:('x86_64',{}))
    assert main(['--home',str(base),'--json','profile','show'])==0
    assert len(json.loads(capsys.readouterr().out)['instances'])==4
    assert main(['--home',str(base),'--json','profile','check','ubuntu24'])==0
    assert json.loads(capsys.readouterr().out)['profiles'][0]['status']=='buildable'
    args=['--home',str(base),'--json','profile','check']
    assert main(args)==0
    assert {row['name'] for row in json.loads(capsys.readouterr().out)['profiles']}==set(profiles.presets())
    assert main(['--home',str(base),'profile','check'])==0
    text=capsys.readouterr().out
    assert all(name in text for name in profiles.presets())
    def blocked(*args, **kwargs):
        raise ForgeError('Missing host prerequisites')
    monkeypatch.setattr(profiles,'_prerequisites',blocked)
    assert main(args)==0
    assert len(json.loads(capsys.readouterr().out)['profiles'])==4
    assert main([*args,'ubuntu24'])==2
    assert json.loads(capsys.readouterr().out)['profiles'][0]['status'] in {'blocked','unsupported'}
    assert main([*args,'unknown'])==2
    capsys.readouterr()
    assert not base.exists()
    monkeypatch.setattr(profiles,'host',lambda:{'platform':'linux','system':'almalinux','version':'9','machine':'x86_64','libc':'glibc 2.34'})
    with pytest.raises(ForgeError,match='No project profile'):apt_profiles.ensure_active(ForgeHome(base))
    assert not base.exists()


def test_saved_choice_follows_compatibility_and_stays_read_only(model, monkeypatch):
    base, _ = model
    profiles.create(base, "ubuntu24")
    path = profiles.selection_path(base)
    index = read_json(path)
    row = index["hosts"].pop(profiles._host_id(profiles.host()))
    legacy = {**row["host"], "system": "ubuntu", "version": "24.04", "libc": "glibc 2.35"}
    row["host"] = legacy
    marker = base.root / "profiles/ubuntu24/metadata.json"
    data = read_json(marker)
    data["host"] = legacy
    write_json(marker, data)
    write_json(path, {"schema_version": 3, "hosts": {"linux|ubuntu|24.04|x86_64|glibc 2.35": row}})
    before = path.read_bytes()
    monkeypatch.setattr(profiles, "host", lambda: {**legacy, "system": "rocky", "version": "9.3", "libc": "glibc 2.39"})
    assert apt_profiles.active_home(base).root.name == "ubuntu24"
    assert path.read_bytes() == before
    monkeypatch.setattr(profiles, "host", lambda: {**legacy, "libc": "glibc 2.34"})
    with pytest.raises(ForgeError, match="glibc"):
        apt_profiles.active_home(base)
    assert path.read_bytes() == before


def test_several_legacy_choices_require_an_explicit_use(model):
    base, _ = model
    profiles.create(base, "ubuntu24")
    profiles.create(base, "ubuntu26")
    current = profiles.host()
    write_json(profiles.selection_path(base), {"schema_version": 3, "hosts": {
        "linux|ubuntu|22.04|x86_64|glibc 2.35": {"id": "ubuntu24", "host": {**current, "libc": "glibc 2.35"}},
        "linux|ubuntu|24.04|x86_64|glibc 2.39": {"id": "ubuntu26", "host": {**current, "libc": "glibc 2.39"}},
    }})
    with pytest.raises(ForgeError, match="Several profiles") as caught:
        apt_profiles.active_home(base)
    assert "jforge profile use ubuntu24" in caught.value.hint
    assert "jforge profile use ubuntu26" in caught.value.hint


def test_unselected_default_profile_is_not_offered_as_a_command(tmp_path):
    base = ForgeHome(tmp_path / "forge")
    base.initialize()
    scope = base.root / "profiles/default"
    scope.mkdir(parents=True)
    write_json(scope / "metadata.json", {
        "schema_version": 3, "kind": "profile", "model": "builtin-profile/1", "id": "default",
    })
    with pytest.raises(ForgeError, match="No project profile") as caught:
        apt_profiles.active_home(base)
    assert caught.value.hint == "jforge profile show"


def test_profile_remove_requires_yes_and_dry_run_keeps_the_tree(model, capsys):
    base, _ = model
    profiles.create(base, "ubuntu24")
    marker = base.root / "profiles/ubuntu24/metadata.json"
    assert main(["--home", str(base.root), "profile", "remove", "ubuntu24"]) == 2
    assert marker.is_file()
    assert "--yes" in capsys.readouterr().err
    assert main(["--home", str(base.root), "--json", "profile", "remove", "ubuntu24", "--dry-run"]) == 0
    assert marker.is_file()
    capsys.readouterr()
    assert main(["--home", str(base.root), "profile", "remove", "ubuntu24", "--yes"]) == 0
    assert not marker.exists()


def test_package_queries_survive_a_drifted_python(model, capsys):
    base, _ = model
    profiles.create(base, "ubuntu24")
    marker = base.root / "profiles/ubuntu24/metadata.json"
    data = read_json(marker)
    data["python"]["version"] = "0.0.0"
    write_json(marker, data)
    assert main(["--home", str(base.root), "--json", "apt", "list"]) == 0
    capsys.readouterr()
    assert main(["--home", str(base.root), "apt", "install", "cmake"]) == 2
    assert "Python" in capsys.readouterr().err


def test_profile_show_reports_only_the_latest_history(model, capsys):
    base, _ = model
    profiles.create(base, "ubuntu24")
    history = base.root / "profiles/ubuntu24/history"
    for number in range(7):
        folder = history / f"{number:04d}-install"
        folder.mkdir(parents=True)
        write_json(folder / "result.json", {"history": f"{number:04d}", "action": "install", "status": "passed"})
    assert main(["--home", str(base.root), "--json", "profile", "show", "ubuntu24"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["history_count"] == 7
    assert [row["history"] for row in payload["history"]] == ["0002", "0003", "0004", "0005", "0006"]
    assert payload["history_dir"].endswith("profiles/ubuntu24/history")


def test_create_dry_run_does_not_promise_to_replace_an_unusable_choice(model, monkeypatch, capsys):
    base, _ = model
    profiles.create(base, "ubuntu24")
    marker = base.root / "profiles/ubuntu24/metadata.json"
    data = read_json(marker)
    data["host"] = {**data["host"], "libc": "glibc 2.50"}
    write_json(marker, data)
    monkeypatch.setattr(profiles, "check", lambda *args, **kwargs: {"profiles": []})
    assert main(["--home", str(base.root), "--json", "profile", "create", "ubuntu26", "--dry-run"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["selected"] is False and payload["next"] == "jforge profile use ubuntu26"
    assert "will_select" not in payload


def test_create_replaces_a_missing_selection(model):
    import shutil

    base, _ = model
    profiles.create(base, "ubuntu24")
    shutil.rmtree(base.root / "profiles/ubuntu24")
    ready = profiles.create(base, "ubuntu26")
    assert ready["selected"] is True
    assert profiles.selection(base)["id"] == "ubuntu26"


def test_ready_homebrew_tools_recheck_changed_binaries(tmp_path):
    from jarvis_forge.storage import digest

    binary = tmp_path / "clang"
    binary.write_text("original")
    data = {"backend": "homebrew", "fingerprints": {str(binary): digest(binary)}}
    profiles._check_ready_tools(data)
    binary.write_text("changed")
    with pytest.raises(ForgeError, match="changed"):
        profiles._check_ready_tools(data)
