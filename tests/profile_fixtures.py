"""Disposable platform/profile records backed by existing local build tools.

No package installation, user shell changes, network or compiler bootstrap.
"""
from pathlib import Path
import shutil

from jarvis_forge import unified_profiles as profiles
from jarvis_forge.profile_entry import tools_identity, tools_text
from jarvis_forge.storage import ForgeHome,digest,read_json,write_json,write_text


def project_profile(base,name='default',*,select=True,real_compiler=False):
    base.initialize()
    scope=profiles._scoped_home(base,'profiles',name)
    platform_home=ForgeHome(scope.root/'tools')
    profiles._initialize_scope(base,scope)
    platform=name
    if not (platform_home.root/'metadata.json').exists():
        profiles._initialize_scope(base,platform_home)
        drivers={key:shutil.which(command) or '/usr/bin/'+command for key,command in [('CC','cc'),('CXX','c++')]}
        version = 'test'
        if real_compiler:
            import subprocess
            from jarvis_forge.toolchains import DRIVERS, spack_requirements
            drivers = {key: shutil.which(command) for key, command in DRIVERS.items()}
            for key, path in drivers.items():
                if not path:
                    raise RuntimeError(f"Missing test compiler {key} ({DRIVERS[key]})")
            version = subprocess.check_output([drivers['CC'], '-dumpfullversion'], text=True).strip()
        chain={'schema_version':3,'id':platform,'version':version,'target':None,'prefix':'/usr',
               'profile':str(platform_home.root),'drivers':drivers,'tools':{},'runtimes':{},'external':True,
               'fingerprints':{path:digest(Path(path)) for path in drivers.values()}}
        if real_compiler:
            spack_requirements(chain, {})
        script=platform_home.root/'activate.sh'
        write_json(platform_home.root/'metadata.json',{'schema_version':3,'kind':'tool-suite','id':platform,
                    'preset':'ubuntu24','revision':1,'backend':'spack','host':profiles.host(),'target':None,
                    'status':'ready','activation':str(script),'toolchain':chain})
        marker=platform_home.root/'metadata.json'
        data=read_json(marker)
        write_text(script,tools_text(data))
        write_json(marker,{**data,'entry_identity':tools_identity(script)})
    platform_data=read_json(platform_home.root/'metadata.json')
    profiles._initialize_scope(base,scope)
    python=profiles._python()
    write_json(scope.root/'metadata.json',{'schema_version':3,'kind':'profile','model':'builtin-profile/1','id':name,'name':name,
                'preset':'ubuntu24','backend':'spack','host':profiles.host(),'target':None,
                'status':'ready','python':python,'toolchain':platform_data['toolchain'],
                'tools':platform_data,'stage':str(scope.root/'stage'),'apps':[]})
    runtime=scope.root/'spack/runtime';runtime.mkdir(parents=True,exist_ok=True)
    write_text(runtime/'activate.sh','return 0\n')
    write_text(scope.root/'spack/spack.yaml','spack: {specs: []}\n')
    write_json(scope.root/'spack/spack.lock',{'_meta':{'file-type':'spack-lockfile','lockfile-version':5},'roots':[],'concrete_specs':{}})
    engine=base.root/'spack/spack-1.2.2/bin/spack'
    if not engine.exists():write_text(engine,'#!/bin/sh\nexit 1\n',mode=0o700)
    write_json(scope.root/'spack/backend.json',{'schema_version':1,'backend':'spack','python':python,'engine':str(engine.parent.parent),'extension_recipes':False})
    write_json(scope.root/'packages.json',{'schema_version':1,'backend':'spack','last_operation_id':'0001-initialize',
                'activation':str(runtime/'activate.sh'),'spack':{'roots':[],'packages':[],
                'environment':str(scope.root/'spack'),'activation':str(runtime/'activate.sh')}})
    profiles.refresh_activation(scope)
    if select:profiles.set_default(base,name)
    return scope


ENGINE='''import json, shlex, sys
for row in json.load(open(sys.argv[-1])):
    name, value = row["name"], shlex.quote(row["value"])
    if row["type"] == "PrependPath":
        print(f"export {name}={value}${{{name}:+:${name}}}")
    elif row["type"] == "SetEnv":
        print(f"export {name}={value}")
'''


def spack_runtime(scope,rows):
    """Publish a package runtime as a commit does; a stand-in engine renders the settings."""
    import json
    from jarvis_forge import spack_backend
    from jarvis_forge.shell_activation import activation
    engine=Path(spack_backend.settings(scope)['engine']);modules=engine/'lib/spack/spack'
    for relative,text in {'__init__.py':'','main.py':"import runpy, sys\ndef main():\n    runpy.run_path(sys.argv[0], run_name='__main__')\n",
                          'stage.py':'class Stage:\n    def __init__(self, name=None, path=None): pass\n',
                          'store.py':'def use_store(path, extra_data=None): pass\n','bootstrap/__init__.py':'',
                          'bootstrap/config.py':'def is_bootstrapping(): return False\n','util/__init__.py':'',
                          'util/gpg.py':'class Gpg: pass\n'}.items():
        write_text(modules/relative,text)
    write_text(engine/'bin/spack',ENGINE,mode=0o700)
    (scope.root/'spack/config').mkdir(parents=True,exist_ok=True)
    runtime=scope.root/'spack/runtime'
    shutil.copy2(Path(spack_backend.__file__).with_name('spack_bridge.py'),runtime/'spack_bridge.py')
    write_text(runtime/'modifications.json',json.dumps(rows,indent=2)+'\n')
    adapter=runtime/'spack-environment.sh'
    write_text(adapter,spack_backend._adapter_script(scope,scope.root/'spack',runtime))
    write_text(runtime/'activate.sh',activation(scope,[adapter],extra_variables={row['name'] for row in rows},
               extra_paths={row['name'] for row in rows if 'Path' in row['type']}))
    profiles.refresh_activation(scope)
    return runtime


def published_receipt(home,scope,manifest,*,apps=(),packages=()):
    """Write the receipt and dependency record of one app that a test supplies ready-made."""
    from jarvis_forge import app_dependencies
    managed=profiles.record(scope) or {'id':scope.root.name,'python':{}}
    manifest={'status':'ready','output':'installation','contract':'cmake-prefix/v1','features':[],'evidence':{},'files':{},
              'context':{'cxx_standard':'unspecified'},'profile_instance':managed['id'],'dependencies':[row['artifact_id'] for row in apps],**manifest}
    receipt=app_dependencies.receipt_path(home,manifest['artifact_id'])
    manifest['dependency_record']=app_dependencies.publish(receipt.parent,{'schema_version':1,'kind':'app-dependencies',
        'owner':{'home':str(home.root),'profile':managed['id'],'profile_root':str(scope.root),'app':manifest['build_id'],
                 'output':manifest['output'],'artifact_id':manifest['artifact_id']},
        'conditions':{'python':managed['python']},'inputs':{'request':{}},
        'native':{'steps':[],'packages':list(packages),'tools':[]},'apps':list(apps),'checks':[]})
    write_json(receipt,manifest)
    return manifest


def enabled_app(home,scope,name,*,version='1.0',apps=(),packages=(),enabled=True):
    """Register one app with its dependency record; return the binding a consumer records."""
    identity=f'{name}-{version}-'+str(len(list((home.root/'builds/artifacts').glob('*'))))
    bound=[{'uses':['requested'],'external':False,'dependencies':[],**{key:row[key] for key in ('name','version','hash','prefix')}} for row in packages]
    published_receipt(home,scope,{'artifact_id':identity,'build_id':name,'version':version},apps=apps,packages=bound)
    marker=scope.root/'metadata.json'
    data=read_json(marker) if marker.is_file() else {'kind':'test-fixture'}
    activation=scope.root/'apps'/identity/'activate.sh'
    write_text(activation,'return 0\n')
    data.setdefault('apps',[]).append({'activation':str(activation),'name':name,'build_id':name,'output':'installation','version':version,'artifact_id':identity,'enabled':enabled})
    write_json(marker,data)
    return {'app':name,'version':version,'artifact_id':identity,'output':'installation',
            'manifest_sha256':digest(home.root/'builds/artifacts'/identity/'manifest.json')}


class NativeStore:
    """A deterministic stand-in for Spack's committed graph inside one profile.

    Packages are declared as NAME=(version, {dependency: deptypes}); `build` changes
    a package's identity without changing its version or prefix.
    """
    def __init__(self,catalog):
        self.catalog={name:{'version':version,'edges':dict(edges),'build':'a'} for name,(version,edges) in catalog.items()}
        self.calls=[];self.before_publish=None

    def hash(self,name):
        row=self.catalog[name]
        return '-'.join([name,row['version'],row['build'],*(self.hash(dep) for dep in sorted(row['edges']))])

    def closure(self,names,types={'link','run'}):
        result=[];pending=list(names)
        while pending:
            name=pending.pop(0)
            if name in result:continue
            result.append(name)
            pending+=[dep for dep,kinds in self.catalog[name]['edges'].items() if types&set(kinds)]
        return result

    def row(self,scope,name,roots=()):
        data=self.catalog[name]
        return {'name':name,'version':data['version'],'hash':self.hash(name),'root':name in roots,'external':False,'installed':True,
                'prefix':str(scope.root/'pkg'/(name+'-'+data['version'])),'spec':f"{name}@={data['version']}",
                'node':{'name':name,'version':data['version'],'hash':self.hash(name),'arch':{'target':'x86_64'},'parameters':{},
                        'dependencies':[{'name':dep,'hash':self.hash(dep),'parameters':{'deptypes':list(kinds),'virtuals':[]}}
                                        for dep,kinds in sorted(data['edges'].items())]}}

    def deposit(self,scope,name):
        """Write what a native install leaves in its own prefix."""
        row=self.row(scope,name);prefix=Path(row['prefix'])
        (prefix/'include').mkdir(parents=True,exist_ok=True);(prefix/'lib').mkdir(exist_ok=True)
        (prefix/'include'/(name+'.h')).write_text(f'#define {name.upper().replace("-","_")}_BUILD "{row["hash"]}"\n')
        (prefix/'lib'/f'lib{name}.so').write_text(row['hash'])
        write_json(prefix/'.spack/spec.json',{'spec':{'nodes':[row['node']]}})
        write_json(prefix/'metadata.json',{'schema_version':1,'kind':'package','name':name,'version':row['version'],'identity':{'dag_hash':row['hash']}})

    def settings(self,scope,names):
        rows=[]
        for name in reversed(self.closure(names)):
            prefix=self.row(scope,name)['prefix']
            rows+=[{'type':'PrependPath','name':'CMAKE_PREFIX_PATH','value':prefix,'separator':':'},
                   {'type':'PrependPath','name':'PKG_CONFIG_PATH','value':prefix+'/lib/pkgconfig','separator':':'},
                   {'type':'SetEnv','name':name.upper().replace('-','_')+'_DIR','value':prefix}]
        return rows

    def _ready(self,row):
        record=Path(row['prefix'])/'metadata.json'
        return record.is_file() and read_json(record)['identity']['dag_hash']==row['hash']

    def transact(self,scope,action,specs=(),*,scoped=False,dry_run=False,confirm=None,**options):
        from jarvis_forge import spack_backend
        from jarvis_forge.package_lifecycle import protect_apps
        from jarvis_forge.package_operations import locked
        self.calls.append((action,list(specs)) if not dry_run else ('plan',list(specs)))
        names=[spack_backend.name_of(spec) for spec in specs]
        state=read_json(scope.root/'packages.json');selected=state['spack'];before=dict(selected)
        if action=='remove':
            # As the real backend: the app check runs before anything changes.
            protect_apps(scope,{'remove':[self.row(scope,name) for name in names]})
            roots=[name for name in selected['roots'] if name not in names]
        elif scoped or action=='release':roots=spack_backend._requested_roots(before,action,list(specs),scoped)
        else:roots=list(dict.fromkeys([*selected['roots'],*names]))
        owned=spack_backend._environment_roots(before,action,list(specs),roots,scoped)
        top=[spack_backend.name_of(spec) for spec in roots]
        rows=[self.row(scope,name,top) for name in self.closure(top)]
        missing=[row for row in rows if not self._ready(row)]
        changes={'install':[row for row in missing if not Path(row['prefix']).exists()],
                 'rebuild':[row for row in missing if Path(row['prefix']).exists()],'remove':[]}
        if scoped or dry_run:
            protect_apps(scope,changes)
            if dry_run:return {'changes':changes,'packages':rows,'roots':roots,'dry_run':True,'state_committed':False}
            if changes['rebuild']:confirm(changes)
        with locked(scope):
            for row in missing:self.deposit(scope,row['name'])
        selected.update(roots=roots,packages=rows)
        selected.pop('environment_roots',None)
        if owned:selected['environment_roots']=owned
        state['last_operation_id']=f'{len(self.calls):04d}-{action}'
        write_json(scope.root/'packages.json',state)
        # Every native commit rewrites the shared lock and runtime of the profile.
        write_json(scope.root/'spack/spack.lock',{'_meta':{'operation':state['last_operation_id']},
            'roots':[{'hash':self.hash(spack_backend.name_of(spec)),'spec':spec} for spec in roots],
            'concrete_specs':{row['hash']:row['node'] for row in rows}})
        direct=[spack_backend.name_of(spec) for spec in roots if spec not in owned]
        loaded=[row for row in rows if row['name'] in self.closure(direct)]
        write_text(scope.root/'spack/runtime/activate.sh',''.join(f"export {row['name'].upper().replace('-','_')}_DIR={row['prefix']}\n" for row in loaded)+'return 0\n')
        profiles.refresh_activation(scope);profiles.sync_definition(scope)
        if self.before_publish:self.before_publish(scope)
        return {'activation':state['activation'],'lockfile':str(scope.root/'spack/spack.lock'),'roots':roots,'packages':rows,
                'changes':changes if scoped else {'install':[],'rebuild':[],'remove':[]},'state_committed':True,
                'operation_id':state['last_operation_id'],
                'selection':{'requests':[{'request':spec,'name':name,'hash':self.hash(name)} for spec,name in zip(specs,names)
                                         if action not in {'remove','release'}],
                             'modifications':self.settings(scope,names if action not in {'remove','release'} else [])}}
