"""Install real tiny CMake apps in disposable profiles without native package downloads."""
from pathlib import Path
import json
import pytest
import yaml
from jarvis_forge import build_apps,builds,unified_profiles as profiles
from jarvis_forge.storage import ForgeHome,ForgeError,read_json
from profile_fixtures import project_profile
from test_project_builds import projects


@pytest.fixture
def home(tmp_path):
    home=ForgeHome(tmp_path/'forge');project_profile(home)
    return home


def test_internal_workspace_build_and_prefix_belong_to_profile(home,projects):
    producer,_=projects
    result=build_apps.install(home,str(producer),confirm=lambda plan:None)
    assert result['status']=='passed',result
    scope=home.root/'profiles/default';workspace=scope/'src/tiny-1.0'
    assert (workspace/'build.yaml').is_file() and (scope/'build/tiny-1.0/tiny/CMakeCache.txt').is_file()
    assert (scope/'apps/tiny-1.0/include/value.h').is_file()
    row,=build_apps.installed(home)
    assert row['enabled'] and not row['external'] and row['workspace']==str(workspace)
    again=build_apps.install(home,'tiny',confirm=lambda plan:pytest.fail('Reuse must not rebuild'))
    assert again['status']=='passed' and not again['runs']


def test_version_switch_reenables_without_building_and_autoremove_reclaims_old_versions(home,projects):
    producer,_=projects
    first=build_apps.install(home,str(producer),confirm=lambda plan:None);assert first['status']=='passed',first
    config=yaml.safe_load(producer.read_text());config['steps'][0]['with']['export']['version']='2.0';producer.write_text(yaml.safe_dump(config))
    second=build_apps.install(home,str(producer),confirm=lambda plan:None);assert second['status']=='passed',second
    rows=build_apps.installed(home);assert len(rows)==2
    assert [row['version'] for row in rows if row['enabled']]==['2.0']
    result=build_apps.install(home,'tiny@1.0',confirm=lambda plan:None)
    assert result['status']=='passed' and not result['runs']
    assert (home.root/'profiles/default/apps/tiny-2.0').is_dir()
    build_apps.autoremove(home,confirm=lambda plan:None)
    assert not (home.root/'profiles/default/apps/tiny-2.0').exists()
    assert not (home.root/'profiles/default/src/tiny-2.0').exists()
    assert (home.root/'profiles/default/apps/tiny-1.0/include/value.h').is_file()


def test_same_version_rebuild_failure_restores_prefix_metadata_and_activation(home,projects):
    producer,_=projects
    first=build_apps.install(home,str(producer),confirm=lambda plan:None);assert first['status']=='passed',first
    workspace=home.root/'profiles/default/src/tiny-1.0';scope=ForgeHome(home.root/'profiles/default')
    prefix=scope.root/'apps/tiny-1.0';before=builds.cmake.manifest(prefix);metadata=(scope.root/'metadata.json').read_bytes();activation=(scope.root/'activate.sh').read_bytes()
    config=yaml.safe_load((workspace/'build.yaml').read_text())
    config['steps'].append({'id':'fail','uses':'command','needs':['tiny'],'with':{'argv':['false']}})
    config['outputs']['installation']['publish_after']=['fail'];(workspace/'build.yaml').write_text(yaml.safe_dump(config))
    failed=build_apps.install(home,'tiny',confirm=lambda plan:None)
    assert failed['status']=='failed',failed
    builds.cmake.verify_manifest(prefix,before)
    assert (scope.root/'metadata.json').read_bytes()==metadata and (scope.root/'activate.sh').read_bytes()==activation


def test_external_workspace_is_excluded_from_profile_activation_and_never_deleted(home,projects,tmp_path):
    producer,_=projects
    workspace=build_apps.fetch(home,str(producer),tmp_path/'user-app')
    result=build_apps.install(home,str(workspace),confirm=lambda plan:None);assert result['status']=='passed',result
    row,=build_apps.installed(home)
    assert row['external'] and Path(row['prefix'])==workspace/'install'
    assert str(workspace) not in (home.root/'profiles/default/activate.sh').read_text()
    build_apps.remove(home,['tiny'],confirm=lambda plan:None)
    assert (workspace/'install/include/value.h').is_file() and (workspace/'build.yaml').is_file()
    assert not build_apps.installed(home)


def test_failed_install_automatically_resumes_only_unchanged_inputs(home,projects,tmp_path):
    producer,_=projects
    config=yaml.safe_load(producer.read_text());marker=tmp_path/'ready'
    config['steps'].append({'id':'gate','uses':'command','needs':['tiny'],'with':{'argv':['test','-f',str(marker)]}})
    config['outputs']['installation']['publish_after']=['gate'];producer.write_text(yaml.safe_dump(config))
    failed=build_apps.install(home,str(producer),confirm=lambda plan:None);assert failed['status']=='failed',failed
    marker.touch()
    passed=build_apps.install(home,'tiny',confirm=lambda plan:None);assert passed['status']=='passed',passed
    assert passed['runs'][0]['run_id']==failed['runs'][0]['run_id']


def test_dependencies_are_prepared_and_removal_checks_enabled_consumers(home,projects):
    _,consumer=projects
    result=build_apps.install(home,str(consumer),confirm=lambda plan:None);assert result['status']=='passed',result
    assert {row['name'] for row in build_apps.installed(home)}=={'tiny','consumer'}
    with pytest.raises(ForgeError,match='consumer'):build_apps.remove(home,['tiny'],confirm=lambda plan:None)
    build_apps.remove(home,['consumer'],confirm=lambda plan:None)
    build_apps.remove(home,['tiny'],confirm=lambda plan:None)
    assert not build_apps.installed(home)


def test_dependency_version_switch_refuses_enabled_consumers(home,projects):
    producer,consumer=projects
    assert build_apps.install(home,str(consumer),confirm=lambda plan:None)['status']=='passed'
    original=(home.root/'profiles/default/activate.sh').read_bytes()
    config=yaml.safe_load(producer.read_text());config['steps'][0]['with']['export']['version']='2.0';producer.write_text(yaml.safe_dump(config))
    with pytest.raises(ForgeError,match='consumer'):build_apps.install(home,str(producer),confirm=lambda plan:None)
    assert (home.root/'profiles/default/activate.sh').read_bytes()==original
    assert not (home.root/'profiles/default/apps/tiny-2.0').exists()


def test_failed_rebuild_of_an_edited_recipe_keeps_the_last_good_workspace_record(home,projects):
    producer,_=projects
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    workspace=home.root/'profiles/default/src/tiny-1.0';original=(workspace/'metadata.json').read_bytes()
    config=yaml.safe_load((workspace/'build.yaml').read_text());config['steps'][0]['with']['targets']=['does-not-exist'];(workspace/'build.yaml').write_text(yaml.safe_dump(config))
    assert build_apps.install(home,'tiny',confirm=lambda plan:None)['status']=='failed'
    assert (workspace/'metadata.json').read_bytes()==original


def test_catalog_upgrade_installs_new_version_and_preserves_old(home,projects,monkeypatch):
    producer,_=projects
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    monkeypatch.setattr(build_apps.build_catalog,'acquire',lambda *a,**kw:producer)
    config=yaml.safe_load(producer.read_text());config['steps'][0]['with']['export']['version']='2.0';producer.write_text(yaml.safe_dump(config))
    planned=build_apps.upgrade(home,dry_run=True)
    assert planned['apps'][0]['version']=='2.0' and not (home.root/'profiles/default/apps/tiny-2.0').exists()
    result=build_apps.upgrade(home,confirm=lambda plan:None)
    assert result['status']=='passed',result
    assert [row['version'] for row in build_apps.installed(home) if row['enabled']]==['2.0']
    assert (home.root/'profiles/default/apps/tiny-1.0/include/value.h').is_file()


def test_same_version_catalog_upgrade_restores_recipe_on_failure(home,projects,monkeypatch):
    producer,_=projects
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    monkeypatch.setattr(build_apps.build_catalog,'acquire',lambda *a,**kw:producer)
    workspace=home.root/'profiles/default/src/tiny-1.0';original=(workspace/'build.yaml').read_bytes()
    config=yaml.safe_load(producer.read_text());config['steps'][0]['with']['targets']=['invalid-target'];producer.write_text(yaml.safe_dump(config))
    result=build_apps.upgrade(home,confirm=lambda plan:None)
    assert result['status']=='failed'
    assert (workspace/'build.yaml').read_bytes()==original
    assert (home.root/'profiles/default/apps/tiny-1.0/include/value.h').is_file()


def test_external_workspace_profile_rebuild_failure_restores_old_owner(home,projects,tmp_path):
    from profile_fixtures import project_profile
    from jarvis_forge.storage import write_json
    producer,_=projects
    workspace=build_apps.fetch(home,str(producer),tmp_path/'external')
    assert build_apps.install(home,str(workspace),confirm=lambda plan:None)['status']=='passed'
    before=(workspace/'metadata.json').read_bytes();activation=(workspace/'activate.sh').read_bytes()
    old=(home.root/'profiles/default/metadata.json').read_bytes()
    second=project_profile(home,'second')
    config=yaml.safe_load((workspace/'build.yaml').read_text());config['steps'][0]['with']['targets']=['invalid-target'];(workspace/'build.yaml').write_text(yaml.safe_dump(config))
    failed=build_apps.install(home,str(workspace),scope=second,rebuild=True,confirm=lambda plan:None)
    assert failed['status']=='failed'
    assert (workspace/'metadata.json').read_bytes()==before and (workspace/'activate.sh').read_bytes()==activation
    assert (home.root/'profiles/default/metadata.json').read_bytes()==old
    assert not build_apps.installed(home,second)


def test_root_python_preflight_fails_before_fetching_dependency(home,projects,monkeypatch):
    producer,consumer=projects
    config=yaml.safe_load(consumer.read_text());config['steps'].insert(0,{'id':'preflight','uses':'check','with':{'spec':{'python':{'modules':['nonexistent_forge_preflight_module']}}}})
    consumer.write_text(yaml.safe_dump(config))
    original=build_apps.fetch
    def fetch(base,reference,*args,**kwargs):
        if str(reference)==str(producer):pytest.fail('Dependency must not be fetched before checking parent Python')
        return original(base,reference,*args,**kwargs)
    monkeypatch.setattr(build_apps,'fetch',fetch)
    with pytest.raises(ForgeError,match='nonexistent_forge_preflight_module'):
        build_apps.install(home,str(consumer),confirm=lambda plan:None)
    assert not build_apps.installed(home)


def test_cross_profile_plan_failure_does_not_change_workspace_owner(home,projects,tmp_path,monkeypatch):
    producer,_=projects
    workspace=build_apps.fetch(home,str(producer),tmp_path/'external')
    assert build_apps.install(home,str(workspace),confirm=lambda plan:None)['status']=='passed'
    before=(workspace/'metadata.json').read_bytes()
    second=project_profile(home,'second')
    def fail(*args,**kwargs):raise ForgeError('bad recipe input')
    monkeypatch.setattr(builds,'request_inputs',fail)
    with pytest.raises(ForgeError,match='bad recipe input'):
        build_apps.install(home,str(workspace),scope=second,rebuild=True,confirm=lambda plan:None)
    assert (workspace/'metadata.json').read_bytes()==before


def test_late_rebuild_publication_failure_restores_original_prefix(home,projects,monkeypatch):
    producer,_=projects
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    scope=ForgeHome(home.root/'profiles/default');prefix=scope.root/'apps/tiny-1.0'
    (prefix/'original-sentinel').write_text('keep')
    # The output is not re-enabled from a tampered receipt: force a fresh rebuild.
    original=(scope.root/'metadata.json').read_bytes();activation=(scope.root/'activate.sh').read_bytes()
    sync=profiles.sync_definition;count=[0]
    def fail_late(scope):
        count[0]+=1
        if count[0]>=1:raise ForgeError('cannot publish profile definition')
        return sync(scope)
    monkeypatch.setattr(profiles,'sync_definition',fail_late)
    with pytest.raises(ForgeError,match='cannot publish'):
        build_apps.install(home,'tiny',rebuild=True,confirm=lambda plan:None)
    assert (prefix/'original-sentinel').read_text()=='keep'
    assert (scope.root/'metadata.json').read_bytes()==original and (scope.root/'activate.sh').read_bytes()==activation


def test_successful_same_version_rebuild_replaces_receipt_at_original_prefix(home,projects):
    producer,_=projects
    first=build_apps.install(home,str(producer),confirm=lambda plan:None)
    old=first['apps'][0];prefix=Path(old['prefix'])
    second=build_apps.install(home,'tiny',rebuild=True,confirm=lambda plan:None)
    assert second['status']=='passed',second
    row,=build_apps.installed(home)
    assert row['prefix']==str(prefix) and row['enabled']
    assert builds.artifact(home,row['artifact_id'])['prefix']==str(prefix)
    assert not list((prefix.parent/'rollback').glob('[0-9]*'))


def test_unregistered_app_prefix_is_preserved_before_build(home,projects):
    producer,_=projects
    prefix=home.root/'profiles/default/apps/tiny-1.0';prefix.mkdir(parents=True);(prefix/'user-data').write_text('keep')
    with pytest.raises(ForgeError,match='Unregistered app directory'):
        build_apps.install(home,str(producer),confirm=lambda plan:None)
    assert (prefix/'user-data').read_text()=='keep' and not (prefix/'include').exists()


def test_explicit_version_is_not_overridden_by_another_current_workspace(home,projects,monkeypatch):
    producer,_=projects
    first=build_apps.install(home,str(producer),confirm=lambda plan:None)
    config=yaml.safe_load(producer.read_text());config['steps'][0]['with']['export']['version']='2.0';producer.write_text(yaml.safe_dump(config))
    second=build_apps.install(home,str(producer),confirm=lambda plan:None)
    monkeypatch.chdir(home.root/'profiles/default/src/tiny-2.0')
    enabled=build_apps.install(home,'tiny@1.0',confirm=lambda plan:None)
    assert enabled['status']=='passed' and not enabled['runs']
    assert [row['version'] for row in build_apps.installed(home) if row['enabled']]==['1.0']


def test_initial_publication_failure_does_not_enable_app_and_can_resume(home,projects,monkeypatch):
    producer,_=projects
    scope=ForgeHome(home.root/'profiles/default');before=(scope.root/'metadata.json').read_bytes();activation=(scope.root/'activate.sh').read_bytes()
    sync=profiles.sync_definition
    monkeypatch.setattr(profiles,'sync_definition',lambda scope:(_ for _ in ()).throw(ForgeError('publication failed')))
    with pytest.raises(ForgeError,match='publication failed'):
        build_apps.install(home,str(producer),confirm=lambda plan:None)
    assert (scope.root/'metadata.json').read_bytes()==before and (scope.root/'activate.sh').read_bytes()==activation
    assert not build_apps.installed(home)
    monkeypatch.setattr(profiles,'sync_definition',sync)
    resumed=build_apps.install(home,'tiny',confirm=lambda plan:None)
    assert resumed['status']=='passed',resumed
    assert len(build_apps.installed(home))==1


def test_companion_only_catalog_upgrade_rebuilds_and_preserves_local_edits(home,projects,tmp_path,monkeypatch):
    import hashlib
    producer,_=projects
    script=tmp_path/'accept.py';script.write_text('print("first")\n')
    config=yaml.safe_load(producer.read_text())
    config['steps'].append({'id':'accept','uses':'command','needs':['tiny'],'with':{'argv':['python3','${build_dir}/accept.py']}})
    config['outputs']['installation']['publish_after']=['accept']
    def publish():
        config['resources']=[{'path':'accept.py','sha256':hashlib.sha256(script.read_bytes()).hexdigest()}]
        producer.write_text(yaml.safe_dump(config))
    publish()
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    monkeypatch.setattr(build_apps.build_catalog,'acquire',lambda *a,**kw:producer)
    script.write_text('print("second")\n');publish()
    result=build_apps.upgrade(home,confirm=lambda plan:None)
    assert result['status']=='passed',result
    workspace=home.root/'profiles/default/src/tiny-1.0'
    assert (workspace/'accept.py').read_text()==script.read_text()
    (workspace/'accept.py').write_text('# my edits\n')
    script.write_text('print("third")\n');publish()
    with pytest.raises(ForgeError,match='local edits'):build_apps.upgrade(home,confirm=lambda plan:None)
    assert (workspace/'accept.py').read_text()=='# my edits\n'


def test_wrong_pyenv_blocks_before_app_environment_mutation(home,projects,monkeypatch):
    producer,_=projects
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    before=(home.root/'profiles/default/metadata.json').read_bytes()
    def fail(*args):raise ForgeError('Wrong selected Python')
    monkeypatch.setattr(profiles,'validate_python',fail)
    with pytest.raises(ForgeError,match='Wrong selected Python'):build_apps.install(home,'tiny',confirm=lambda plan:None)
    assert (home.root/'profiles/default/metadata.json').read_bytes()==before


def test_unchanged_yaml_with_new_companion_is_an_upgrade(home,projects,tmp_path,monkeypatch):
    from test_project_builds import workspace_release
    from jarvis_forge import build_catalog
    index=workspace_release(tmp_path,projects)
    build_catalog.update(home,index.as_uri())
    assert build_apps.install(home,'workspace-tiny',confirm=lambda plan:None)['status']=='passed'
    source=build_catalog.resolve(home,'workspace-tiny',local_workspaces=False)
    before=source.read_bytes();script=source.parent/'scripts/accept.py'
    script.write_text(script.read_text()+'print("updated companion")\n')
    monkeypatch.setattr(build_catalog,'acquire',lambda *a,**kw:source)
    planned=build_apps.upgrade(home,dry_run=True)
    assert planned['plans']
    upgraded=build_apps.upgrade(home,confirm=lambda plan:None)
    assert upgraded['status']=='passed',upgraded
    assert source.read_bytes()==before
    assert 'updated companion' in (home.root/'profiles/default/src/workspace-tiny-1.0/scripts/accept.py').read_text()


def test_foreign_forge_workspace_is_not_adopted_by_matching_profile_name(home,projects,tmp_path):
    other=ForgeHome(tmp_path/'other');project_profile(other)
    workspace=build_apps.fetch(home,str(projects[0]),tmp_path/'external')
    before=(workspace/'metadata.json').read_bytes()
    with pytest.raises(ForgeError,match='another Forge home'):
        build_apps.install(other,str(workspace),rebuild=True,confirm=lambda plan:None)
    assert (workspace/'metadata.json').read_bytes()==before


def test_backup_cleanup_failure_preserves_successful_rebuild(home,projects,monkeypatch):
    assert build_apps.install(home,str(projects[0]),confirm=lambda plan:None)['status']=='passed'
    remove=build_apps.shutil.rmtree
    def denied(path,*args,**kwargs):
        if 'rollback' in Path(path).parts:raise PermissionError('cleanup denied')
        return remove(path,*args,**kwargs)
    monkeypatch.setattr(build_apps.shutil,'rmtree',denied)
    result=build_apps.install(home,'tiny',rebuild=True,confirm=lambda plan:None)
    assert result['status']=='passed' and result['cleanup_pending']
    assert builds.artifact(home,result['apps'][0]['artifact_id'])['status']=='ready'


def test_internal_workspace_cannot_be_transferred_to_another_profile(home,projects):
    workspace=build_apps.fetch(home,str(projects[0]));original=(workspace/'metadata.json').read_bytes()
    second=project_profile(home,'second')
    with pytest.raises(ForgeError,match='Internal app workspaces'):
        build_apps.install(home,str(workspace),scope=second,rebuild=True,confirm=lambda plan:None)
    assert (workspace/'metadata.json').read_bytes()==original
    assert not (second.root/'apps/tiny-1.0').exists()


def test_dependency_build_uses_requested_shared_cxx_standard(home,projects):
    _,consumer=projects
    result=build_apps.install(home,str(consumer),parameters={'cxx_standard':20},confirm=lambda plan:None)
    assert result['status']=='passed',result
    for app in build_apps.installed(home):
        assert builds.artifact(home,app['artifact_id'])['context']['cxx_standard']=='20'


@pytest.fixture
def tool(tmp_path):
    """One executable that prints its source revision, with a build the test can break."""
    from test_project_builds import save
    source=tmp_path/'tool-src';source.mkdir()
    def revision(text):
        (source/'main.cpp').write_text('#include <cstdio>\nint main(){puts("'+text+'");return 0;}\n')
    revision('first')
    (source/'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.20)
project(Tool LANGUAGES CXX)
add_executable(tool main.cpp)
install(TARGETS tool DESTINATION bin)
''')
    recipe=save(tmp_path/'tool.yaml',id='tool',sources={'tool':{'path':str(source)}},steps=[
        {'id':'tool','uses':'cmake.project','with':{'source':'${sources.tool}','export':{'package':'Tool','version':'1.0'}}}],
        outputs={'installation':{'step':'tool','publish_after':['tool']}})
    from types import SimpleNamespace
    return SimpleNamespace(recipe=recipe,revision=revision,source=source)


def installed_state(home,workspace=None):
    """Everything a failed rebuild must leave as it was, read from the disk."""
    scope=home.root/'profiles/default';workspace=workspace or scope/'src/tool-1.0'
    files=[scope/'metadata.json',scope/'activate.sh',scope/'profile.yaml',workspace/'metadata.json',workspace/'activate.sh',
           *sorted((home.root/'builds/artifacts').glob('*/manifest.json')),*sorted(workspace.glob('*-activate*.sh'))]
    return {str(path):path.read_bytes() for path in files if path.is_file()}


def run_tool(prefix):
    import subprocess
    return subprocess.run([str(Path(prefix)/'bin/tool')],text=True,capture_output=True,check=True).stdout.strip()


def test_rebuild_that_cannot_allocate_a_backup_keeps_the_original_install(home,tool):
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    scope=home.root/'profiles/default';prefix=scope/'apps/tool-1.0';before=installed_state(home)
    for parent in ('apps','build'):
        (scope/parent/'rollback').mkdir(exist_ok=True)
        (scope/parent/'rollback/.sequence.json').write_text(json.dumps({'schema_version':1,'kind':'sequence','next':'broken'}))
        tool.revision('second')
        with pytest.raises(ForgeError,match='Invalid sequence metadata'):
            build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)
        assert run_tool(prefix)=='first'
        assert (scope/'build/tool-1.0/tool/CMakeCache.txt').is_file()
        assert installed_state(home)==before
        (scope/parent/'rollback/.sequence.json').unlink()
    result=build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)
    assert result['status']=='passed' and run_tool(prefix)=='second'


@pytest.mark.parametrize('where',['mkdir','rename','journal'])
def test_failure_on_the_second_path_restores_the_first(home,tool,monkeypatch,where):
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    scope=home.root/'profiles/default';prefix=scope/'apps/tool-1.0';before=installed_state(home)
    tool.revision('second')
    with monkeypatch.context() as patch:
        if where=='mkdir':
            original=build_apps.sequence
            def allocate(parent,action):
                if Path(parent)==scope/'build/rollback':raise PermissionError('cannot create backup directory')
                return original(parent,action)
            patch.setattr(build_apps,'sequence',allocate)
        elif where=='rename':
            rename=Path.rename
            def move(path,target):
                if path==scope/'build/tool-1.0':raise OSError(18,'Cross-device link')
                return rename(path,target)
            patch.setattr(Path,'rename',move)
        else:
            write=build_apps.write_json
            def record(path,value):
                if Path(path).name==build_apps.JOURNAL and [row for row in value['paths'] if row['state']=='moved']:
                    raise OSError(28,'No space left on device')
                return write(path,value)
            patch.setattr(build_apps,'write_json',record)
        with pytest.raises(OSError):
            build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)
    assert run_tool(prefix)=='first' and (scope/'build/tool-1.0/tool/CMakeCache.txt').is_file()
    assert installed_state(home)==before
    assert not (scope/'src/tool-1.0'/build_apps.JOURNAL).exists()
    assert not [p for parent in ('apps','build') for p in (scope/parent/'rollback').glob('[0-9]*')]


def test_publication_failure_restores_program_receipts_and_entry(home,tool,monkeypatch):
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    scope=home.root/'profiles/default';before=installed_state(home);tool.revision('second')
    with monkeypatch.context() as patch:
        patch.setattr(profiles,'sync_definition',lambda scope:(_ for _ in ()).throw(ForgeError('cannot publish')))
        with pytest.raises(ForgeError,match='cannot publish'):
            build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)
    assert run_tool(scope/'apps/tool-1.0')=='first' and installed_state(home)==before
    row,=build_apps.installed(home)
    assert builds.artifact(home,row['artifact_id'])['status']=='ready'


def test_external_workspace_rebuild_failure_keeps_user_files(home,tool,tmp_path):
    workspace=build_apps.fetch(home,str(tool.recipe),tmp_path/'user-app')
    assert build_apps.install(home,str(workspace),confirm=lambda plan:None)['status']=='passed'
    (workspace/'notes.txt').write_text('mine');(workspace/'src').mkdir(exist_ok=True);(workspace/'src/patch.diff').write_text('mine')
    before=installed_state(home,workspace)
    (tool.source/'main.cpp').write_text('not C++')
    failed=build_apps.install(home,str(workspace),rebuild=True,confirm=lambda plan:None)
    assert failed['status']=='failed'
    assert run_tool(workspace/'install')=='first' and installed_state(home,workspace)==before
    assert (workspace/'notes.txt').read_text()=='mine' and (workspace/'src/patch.diff').read_text()=='mine'


def test_first_install_failure_removes_nothing_it_did_not_create(home,tool):
    scope=home.root/'profiles/default';neighbour=scope/'apps/other-1.0';neighbour.mkdir(parents=True);(neighbour/'data').write_text('keep')
    (tool.source/'main.cpp').write_text('not C++')
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='failed'
    assert (neighbour/'data').read_text()=='keep' and not build_apps.installed(home)
    # The failed build tree stays, so the same command continues from it.
    assert (scope/'build/tool-1.0/tool/CMakeCache.txt').is_file()
    tool.revision('fixed')
    assert build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)['status']=='passed'
    assert run_tool(scope/'apps/tool-1.0')=='fixed'


def test_foreign_content_at_a_moved_path_stops_recovery_and_is_reported(home,tool,monkeypatch):
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    scope=home.root/'profiles/default';prefix=scope/'apps/tool-1.0';workspace=scope/'src/tool-1.0'
    original=build_apps.sequence
    def allocate(parent,action):
        if Path(parent)==scope/'build/rollback':
            # Another program claims the vacated prefix before the build starts.
            prefix.mkdir();(prefix/'user-data').write_text('keep')
            raise ForgeError('cannot reserve the second backup')
        return original(parent,action)
    with monkeypatch.context() as patch:
        patch.setattr(build_apps,'sequence',allocate)
        with pytest.raises(ForgeError,match='cannot reserve the second backup') as caught:
            build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)
    record=read_json(workspace/build_apps.JOURNAL)
    backup=Path(next(row['backup'] for row in record['paths'] if row['path']==str(prefix)))
    assert (prefix/'user-data').read_text()=='keep' and run_tool(backup)=='first'
    assert str(prefix) in caught.value.hint and str(backup) in caught.value.hint
    # The same refusal repeats without touching either copy.
    with pytest.raises(ForgeError,match='earlier rebuild'):
        build_apps.install(home,'tool',confirm=lambda plan:None)
    assert (prefix/'user-data').read_text()=='keep' and run_tool(backup)=='first'
    # Once the user moves the foreign directory away, the same command finishes the recovery.
    prefix.rename(scope/'apps/mine')
    result=build_apps.install(home,'tool',confirm=lambda plan:None)
    assert result['status']=='passed' and run_tool(prefix)=='first'
    assert not (workspace/build_apps.JOURNAL).exists()


def test_replaced_backup_is_never_restored_over_the_new_content(home,tool,monkeypatch):
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    scope=home.root/'profiles/default';prefix=scope/'apps/tool-1.0'
    execute=builds.execute
    def swap(*args,**kwargs):
        backup,=(scope/'apps/rollback').glob('[0-9]*')
        backup.rename(scope/'apps/elsewhere');backup.mkdir();(backup/'impostor').write_text('x')
        result=execute(*args,**kwargs);raise ForgeError('late failure')
    monkeypatch.setattr(builds,'execute',swap);tool.revision('second')
    with pytest.raises(ForgeError,match='late failure') as caught:
        build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)
    assert run_tool(prefix)=='second' and run_tool(scope/'apps/elsewhere')=='first'
    assert 'changed' in caught.value.hint


def test_interrupted_rebuild_is_recovered_by_the_next_command(home,tool,monkeypatch):
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    scope=home.root/'profiles/default';before=installed_state(home)
    # A killed process never reaches its own rollback.
    with monkeypatch.context() as patch:
        patch.setattr(build_apps.Rebuild,'rollback',lambda self:None)
        patch.setattr(builds,'execute',lambda *a,**kw:(_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)
    assert not (scope/'apps/tool-1.0').exists()
    result=build_apps.install(home,'tool',confirm=lambda plan:pytest.fail('Recovery must not rebuild'))
    assert result['status']=='passed' and not result['runs']
    assert run_tool(scope/'apps/tool-1.0')=='first' and installed_state(home)==before


def test_repeated_rollback_keeps_restored_content(home,tool):
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    scope=ForgeHome(home.root/'profiles/default');workspace=scope.root/'src/tool-1.0';before=installed_state(home)
    tx=build_apps.Rebuild(home,scope,workspace);tx.start()
    assert not (scope.root/'apps/tool-1.0').exists()
    for _ in range(3):
        tx.rollback()
        assert run_tool(scope.root/'apps/tool-1.0')=='first' and installed_state(home)==before


def test_failed_rebuild_keeps_packages_and_apps_committed_meanwhile(home,tool,projects,monkeypatch):
    """The profile entry belongs to every app; a rollback must not restore a stale copy of it."""
    from jarvis_forge.storage import write_json
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    scope=ForgeHome(home.root/'profiles/default');(scope.root/'profile.yaml').write_text('packages: []\napps: []\n')
    def commit(*args,**kwargs):
        state=read_json(scope.root/'packages.json');state['spack']['roots']=['zlib'];write_json(scope.root/'packages.json',state)
        record=read_json(scope.root/'metadata.json');record['note']='committed by another step';write_json(scope.root/'metadata.json',record)
        raise ForgeError('later step failed')
    monkeypatch.setattr(builds,'execute',commit)
    with pytest.raises(ForgeError,match='later step failed'):
        build_apps.install(home,'tool',rebuild=True,confirm=lambda plan:None)
    assert read_json(scope.root/'metadata.json')['note']=='committed by another step'
    assert read_json(scope.root/'packages.json')['spack']['roots']==['zlib']
    assert 'zlib' in (scope.root/'profile.yaml').read_text()
    row,=build_apps.installed(home);assert row['enabled'] and run_tool(row['prefix'])=='first'


def test_failed_in_place_rebuild_reports_programs_that_changed(home,tmp_path):
    """A shared source tree is built in place, so only the files can say what survived."""
    from test_project_builds import save
    source=tmp_path/'shared';source.mkdir()
    (source/'main.cpp').write_text('#include <cstdio>\nint main(){puts("first");return 0;}\n')
    (source/'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.20)
project(Shared LANGUAGES CXX)
set(CMAKE_RUNTIME_OUTPUT_DIRECTORY ${CMAKE_SOURCE_DIR}/bin)
add_executable(shared main.cpp)
''')
    recipe=save(tmp_path/'shared.yaml',id='shared',sources={'shared':{'path':str(source)}},steps=[
        {'id':'shared','uses':'cmake.project','with':{'source':'${sources.shared}','in_place':True,'phases':['configure','build'],
            'required_files':['bin/shared'],'export':{'package':'Shared','version':'1.0'}}},
        {'id':'gate','uses':'command','needs':['shared'],'with':{'argv':['test','!','-e',str(tmp_path/'broken')]}}],
        outputs={'installation':{'step':'shared','publish_after':['gate']}})
    first=build_apps.install(home,str(recipe),confirm=lambda plan:None);assert first['status']=='passed',first
    (tmp_path/'broken').touch()
    (source/'main.cpp').write_text('#include <cstdio>\nint main(){puts("second");return 0;}\n')
    notes=[]
    failed=build_apps.install(home,'shared',rebuild=True,confirm=lambda plan:None,progress=notes.append)
    assert failed['status']=='failed' and any('cannot be rolled back' in note for note in notes)
    changed,=failed['changed_apps']
    assert changed['name']=='shared' and 'modified' in changed['reason']
    with pytest.raises(ForgeError,match='modified'):builds.artifact(home,first['apps'][0]['artifact_id'])


def test_removal_reports_leftover_backups_without_undoing_the_removal(home,tool,monkeypatch):
    assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    remove=build_apps.shutil.rmtree
    def denied(path,*args,**kwargs):
        if 'rollback' in Path(path).parts:raise PermissionError('cleanup denied')
        return remove(path,*args,**kwargs)
    monkeypatch.setattr(build_apps.shutil,'rmtree',denied)
    result=build_apps.remove(home,['tool'],confirm=lambda plan:None)
    assert result['status']=='passed' and result['cleanup_pending'] and not build_apps.installed(home)


def build_cli(home,capsys,*argv):
    from jarvis_forge.cli import main
    code=main(['--home',str(home.root),'--json','build',*argv]);out=capsys.readouterr().out
    return code,json.loads(out)


def selection(home):
    scope=home.root/'profiles/default'
    return {name:(scope/name).read_bytes() for name in ('metadata.json','activate.sh','profile.yaml') if (scope/name).is_file()}


@pytest.mark.parametrize('occupied',['install','build'])
def test_new_workspace_never_takes_over_files_for_a_version_installed_elsewhere(home,projects,tmp_path,capsys,occupied):
    producer,_=projects
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    installed,=build_apps.installed(home);receipts=sorted((home.root/'builds/artifacts').glob('*/*.json'))
    before={str(path):path.read_bytes() for path in receipts};chosen=selection(home)
    workspace=build_apps.fetch(home,str(producer),tmp_path/'second')
    (workspace/occupied).mkdir();(workspace/occupied/'notes.txt').write_text('mine')
    for options in (['--dry-run'],['--yes'],['--rebuild','--yes'],['--rebuild','--dry-run']):
        code,shown=build_cli(home,capsys,'install',str(workspace),*options)
        assert code==2,(options,shown)
        assert str(workspace/occupied) in json.dumps(shown['error']),shown
        assert (workspace/occupied/'notes.txt').read_text()=='mine'
        assert not list(workspace.parent.glob('second/*/rollback')) and not (workspace/build_apps.JOURNAL).exists()
        assert {str(path):path.read_bytes() for path in sorted((home.root/'builds/artifacts').glob('*/*.json'))}==before
        assert selection(home)==chosen
        assert build_apps.installed(home)[0]['status']=='ready'
    assert sorted(path.name for path in workspace.iterdir() if path.name in ('install','build'))==[occupied]
    # Without the foreign directory the same workspace builds normally.
    (workspace/occupied/'notes.txt').unlink();(workspace/occupied).rmdir()
    code,shown=build_cli(home,capsys,'install',str(workspace),'--yes')
    assert code==0 and shown['status']=='passed',shown
    assert (workspace/'install/include/value.h').is_file()
    assert Path(installed['prefix']).is_dir()  # The first installation keeps its files.


def test_failed_build_in_a_new_workspace_resumes_while_the_version_is_installed_elsewhere(home,projects,tmp_path,capsys):
    producer,_=projects
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    workspace=build_apps.fetch(home,str(producer),tmp_path/'second')
    source=Path(yaml.safe_load(producer.read_text())['sources']['tiny']['path'])
    good=(source/'tiny.cpp').read_text();(source/'tiny.cpp').write_text('not C++')
    code,shown=build_cli(home,capsys,'install',str(workspace),'--yes')
    assert shown['status']=='failed' and not (workspace/'install').exists()
    (source/'tiny.cpp').write_text(good)
    code,shown=build_cli(home,capsys,'install',str(workspace),'--yes')
    assert code==0 and shown['status']=='passed',shown
    assert (workspace/'install/include/value.h').is_file()


def interrupt(home,workspace,*,after_build=False):
    """Stop a rebuild the way a killed process does: no rollback runs."""
    import pytest as _pytest
    patch=_pytest.MonkeyPatch()
    execute=builds.execute
    def stop(*args,**kwargs):
        if after_build:
            execute(*args,**kwargs)
        raise KeyboardInterrupt()
    try:
        patch.setattr(build_apps.Rebuild,'rollback',lambda self:None)
        patch.setattr(builds,'execute',stop)
        with _pytest.raises(KeyboardInterrupt):
            build_apps.install(home,str(workspace),rebuild=True,confirm=lambda plan:None)
    finally:
        patch.undo()
    return read_json(workspace/build_apps.JOURNAL)


def backups(record):
    return {row['path']:row.get('backup') for row in record['paths']}


@pytest.mark.parametrize('kind',['file','directory','symlink'])
def test_unknown_content_at_a_vacated_path_survives_recovery(home,tool,tmp_path,capsys,kind):
    workspace=build_apps.fetch(home,str(tool.recipe),tmp_path/'user-app')
    assert build_apps.install(home,str(workspace),confirm=lambda plan:None)['status']=='passed'
    before=installed_state(home,workspace)
    record=interrupt(home,workspace)
    assert record['state']=='building'
    target=workspace/'install';backup=Path(backups(record)[str(target)])
    assert not target.exists() and run_tool(backup)=='first'
    if kind=='file':
        target.write_text('mine')
    elif kind=='directory':
        target.mkdir();(target/'mine.txt').write_text('mine')
    else:
        (tmp_path/'elsewhere').mkdir();target.symlink_to(tmp_path/'elsewhere')
    for command in (['install',str(workspace)],['install',str(workspace)],['remove','tool','--yes']):
        code,shown=build_cli(home,capsys,*command)
        assert code!=0,shown
        text=json.dumps(shown['error'])
        assert str(target) in text and str(backup) in text and 'unknown origin' in text
        assert run_tool(backup)=='first' and (workspace/build_apps.JOURNAL).is_file()
        if kind=='file':
            assert target.read_text()=='mine'
        elif kind=='directory':
            assert (target/'mine.txt').read_text()=='mine'
        else:
            assert target.is_symlink() and (tmp_path/'elsewhere').is_dir()
    # The user moves the content away; the same command finishes the recovery once.
    (target.unlink() if kind!='directory' else target.rename(tmp_path/'kept'))
    code,shown=build_cli(home,capsys,'install',str(workspace))
    assert code==0 and shown['status']=='passed' and not shown['runs'],shown
    assert run_tool(target)=='first' and installed_state(home,workspace)==before
    assert not (workspace/build_apps.JOURNAL).exists()
    code,shown=build_cli(home,capsys,'install',str(workspace))
    assert code==0 and run_tool(target)=='first'


def test_unknown_content_at_a_path_that_did_not_exist_survives_recovery(home,tool,tmp_path,capsys):
    import shutil
    workspace=build_apps.fetch(home,str(tool.recipe),tmp_path/'user-app')
    assert build_apps.install(home,str(workspace),confirm=lambda plan:None)['status']=='passed'
    shutil.rmtree(workspace/'build')  # The rebuild starts without a build tree.
    record=interrupt(home,workspace)
    row,=[row for row in record['paths'] if row['path']==str(workspace/'build')]
    assert row['state']=='absent'
    (workspace/'build').mkdir();(workspace/'build/mine.txt').write_text('mine')
    code,shown=build_cli(home,capsys,'install',str(workspace))
    assert code!=0 and str(workspace/'build') in json.dumps(shown['error'])
    assert (workspace/'build/mine.txt').read_text()=='mine'
    assert run_tool(Path(backups(record)[str(workspace/'install')]))=='first'
    (workspace/'build').rename(tmp_path/'kept')
    code,shown=build_cli(home,capsys,'install',str(workspace))
    assert code==0 and run_tool(workspace/'install')=='first' and not (workspace/'build').exists()


def test_recovery_removes_partial_output_that_the_interrupted_build_created(home,tool,tmp_path,capsys):
    workspace=build_apps.fetch(home,str(tool.recipe),tmp_path/'user-app')
    assert build_apps.install(home,str(workspace),confirm=lambda plan:None)['status']=='passed'
    before=installed_state(home,workspace);tool.revision('second')
    interrupt(home,workspace,after_build=True)
    assert run_tool(workspace/'install')=='second'  # New output exists, not committed.
    (workspace/'notes-activate.sh').write_text('# mine\n')  # A user file with a script-like name.
    tool.revision('first')  # Same inputs as the committed build, so recovery is all that runs.
    code,shown=build_cli(home,capsys,'install',str(workspace))
    assert code==0 and not shown['runs'] and run_tool(workspace/'install')=='first',shown
    assert (workspace/'notes-activate.sh').read_text()=='# mine\n'
    (workspace/'notes-activate.sh').unlink()
    assert installed_state(home,workspace)==before
    assert not list(workspace.glob('rollback/[0-9]*'))


def app_rows(home):
    record=read_json(home.root/'profiles/default/metadata.json')
    return {(row['name'],row['version']):(row['artifact_id'],row['enabled']) for row in record['apps']}


def entry_loads(home):
    import subprocess
    entry=home.root/'profiles/default/activate.sh'
    return subprocess.run(['bash','--noprofile','--norc','-c','source "$1" && printf %s "$CMAKE_PREFIX_PATH"','bash',str(entry)],
                          capture_output=True,text=True).stdout


@pytest.mark.parametrize('meanwhile',['nothing','package','other-app'])
def test_recovery_keeps_a_version_installed_after_the_interrupted_rebuild(home,projects,tool,monkeypatch,capsys,meanwhile):
    from jarvis_forge.storage import write_json
    producer,_=projects
    scope=home.root/'profiles/default';old=scope/'src/tiny-1.0'
    (scope/'profile.yaml').write_text('packages: []\napps: []\n')
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    first=app_rows(home)[('tiny','1.0')][0]
    interrupt(home,old,after_build=True)  # The interrupted rebuild has published its own 1.0 row.
    config=yaml.safe_load(producer.read_text());config['steps'][0]['with']['export']['version']='1.2';producer.write_text(yaml.safe_dump(config))
    assert build_apps.install(home,str(producer),confirm=lambda plan:None)['status']=='passed'
    newer=app_rows(home)[('tiny','1.2')][0]
    if meanwhile=='package':
        state=read_json(scope/'packages.json');state['spack']['roots']=['zlib'];write_json(scope/'packages.json',state)
    elif meanwhile=='other-app':
        assert build_apps.install(home,str(tool.recipe),confirm=lambda plan:None)['status']=='passed'
    receipt=(home.root/'builds/artifacts'/newer/'manifest.json').read_bytes()
    prefix=scope/'apps/tiny-1.2';files=builds.cmake.manifest(prefix)
    build_apps._recover(home,old)  # Recovery alone.
    rows=app_rows(home)
    assert rows[('tiny','1.2')]==(newer,True) and rows[('tiny','1.0')]==(first,False)
    assert (home.root/'builds/artifacts'/newer/'manifest.json').read_bytes()==receipt
    builds.cmake.verify_manifest(prefix,files)
    assert str(prefix) in entry_loads(home) and str(scope/'apps/tiny-1.0') not in entry_loads(home)
    chosen={(row['name'],row['version']):row['enabled'] for row in yaml.safe_load((scope/'profile.yaml').read_text())['apps']}
    assert chosen[('tiny','1.2')] and not chosen[('tiny','1.0')]
    if meanwhile=='package':
        assert read_json(scope/'packages.json')['spack']['roots']==['zlib']
    if meanwhile=='other-app':
        assert rows[('tool','1.0')][1]
    listed={(row['name'],row['version']):(row['enabled'],row['status']) for row in build_apps.installed(home)}
    assert listed[('tiny','1.2')]==(True,'ready') and listed[('tiny','1.0')]==(False,'ready')
    # A later explicit request switches versions; 1.2 stays registered and can come back.
    assert build_apps.install(home,'tiny@1.0',confirm=lambda plan:pytest.fail('no build'))['status']=='passed'
    assert app_rows(home)[('tiny','1.2')]==(newer,False) and app_rows(home)[('tiny','1.0')]==(first,True)
    assert build_apps.install(home,'tiny@1.2',confirm=lambda plan:pytest.fail('no build'))['status']=='passed'
    assert app_rows(home)[('tiny','1.2')]==(newer,True)
