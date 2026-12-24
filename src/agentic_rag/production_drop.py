"""Scoped production KB disposal. One trusted administrator; stop other workers.

No wildcard deletes, no schema history rewrite and no FK disabling. A durable
plan survives Registry removal. All resources are revalidated before deletion.
"""
import ipaddress
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from agentic_rag.domain.contracts import AssetRef
from agentic_rag.indexing.generation_documents import index_spec
from agentic_rag.indexing.opensearch import normalized_mapping, safe_index
from agentic_rag.publication.index_validation import ProductionIndexEvidence, check_evidence
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry import migrations, pending_preparation_schema as prep_schema
from agentic_rag.registry import pending_publication_schema as pub_schema, pending_production_schema as prod_schema
from agentic_rag.registry import production_drop_gate as gate
from agentic_rag.registry.drop_inventory import scoped_registry_keys
from agentic_rag.registry.offline_disposal_rehearsal import _TARGET_TABLES
from agentic_rag.registry.publications import PublicationRepositories


class DropError(ValueError):
    pass


class IndexOwner:
    def __init__(self,url,cluster_uuid,*,transport=None):
        try:
            p=urlsplit(url);local=p.hostname=='localhost' or ipaddress.ip_address(p.hostname).is_loopback;port=p.port or 80
        except (TypeError,ValueError):
            raise DropError('Loopback HTTP endpoint required') from None
        if not local or p.scheme!='http' or p.username is not None or p.path not in ('','/') or p.query or p.fragment:
            raise DropError('Loopback HTTP endpoint required')
        if not isinstance(cluster_uuid,str) or not cluster_uuid.strip() or cluster_uuid in ('*','_na_'):
            raise DropError('Exact cluster UUID required')
        if transport is not None and type(transport) is not httpx.MockTransport:
            raise DropError('Only a mock transport may be injected')
        host=f'[{p.hostname}]' if ':' in p.hostname else p.hostname
        self.http=httpx.Client(base_url=f'http://{host}:{port}',transport=transport,timeout=10,trust_env=False,follow_redirects=False)
        self.cluster_uuid=cluster_uuid

    def close(self):self.http.close()

    def _request(self,method,path,*,missing=False,params=None,body=None):
        try:
            r=self.http.request(method,path,params=params,json=body)
            if r.status_code==404 and missing:return None
            r.raise_for_status();v=r.json()
            if type(v) is not dict:raise ValueError('object required')
            return v
        except (httpx.HTTPError,ValueError) as exc:
            raise DropError('Index request failed or outcome is unknown') from exc

    def cluster(self):
        x=self._request('GET','/')
        if x.get('cluster_uuid')!=self.cluster_uuid or x.get('version',{}).get('distribution')!='opensearch':
            raise DropError('Cluster identity mismatch')

    def inspect(self,name,uuid,*,missing=False,sealed=True):
        safe_index(name)
        if not isinstance(uuid,str) or not uuid.strip() or uuid in ('*','_na_'):
            raise DropError('Index UUID is not known')
        self.cluster();data=self._request('GET','/'+name,missing=missing)
        if data is None:return False
        if set(data)!={name} or type(data[name]) is not dict or data[name].get('aliases')!={}:raise DropError('Index is ambiguous or has aliases')
        settings=data[name].get('settings',{}).get('index',{})
        if settings.get('uuid')!=uuid or (sealed and str(settings.get('blocks',{}).get('write',False)).lower()!='true'):
            raise DropError('Index UUID or seal mismatch')
        return True

    def abandoned_uuid(self,name,recorded):
        """Identify the index of a cancelled batch; None when it was never created.

        A recorded UUID came from our own create response and must still match.
        Without one the process stopped between create and that record, before
        any document was written: accept only our mapping and an empty index.
        """
        safe_index(name);self.cluster();data=self._request('GET','/'+name,missing=True)
        if data is None:return None
        if set(data)!={name} or type(data[name]) is not dict or data[name].get('aliases')!={}:raise DropError('Index is ambiguous or has aliases')
        observed=data[name].get('settings',{}).get('index',{}).get('uuid')
        if not isinstance(observed,str) or not observed.strip() or observed in ('*','_na_'):raise DropError('Index UUID is not known')
        if recorded is not None:
            if observed!=recorded:raise DropError('Index UUID mismatch')
            return observed
        found=self._request('POST','/'+name+'/_search',body={'size':0,'track_total_hits':True,'query':{'match_all':{}}})
        if (normalized_mapping(data[name].get('mappings')) not in [normalized_mapping(index_spec(v)['mappings']) for v in ('s1','s2')]
                or found.get('hits',{}).get('total')!={'value':0,'relation':'eq'}):
            raise DropError('Unrecorded index is not owned by the cancelled batch')
        return observed

    def names(self,prefix):
        if not re.fullmatch(r'arp-dev-[0-9a-f]{24}-g',prefix):raise DropError('Unsafe index prefix')
        self.cluster();data=self._request('GET','/_resolve/index/'+prefix+'*',params={'expand_wildcards':'all'})
        if set(data)!={'indices','aliases','data_streams'} or data['aliases']!=[] or data['data_streams']!=[] or not isinstance(data['indices'],list):
            raise DropError('Index namespace is ambiguous')
        rows=[r.get('name') for r in data['indices'] if isinstance(r,dict)]
        if len(rows)!=len(data['indices']) or len(rows)!=len(set(rows)) or any(not isinstance(n,str) or not n.startswith(prefix) for n in rows):
            raise DropError('Invalid index namespace result')
        return set(rows)

    def delete(self,name,uuid,*,sealed=True):
        if not self.inspect(name,uuid,missing=True,sealed=sealed):return
        # The exact name, current cluster, empty alias set and UUID were checked.
        result=self._request('DELETE','/'+name)
        if result.get('acknowledged') is not True:raise DropError('Index deletion not acknowledged')
        if self.inspect(name,uuid,missing=True,sealed=sealed):raise DropError('Index deletion not confirmed')


def _expected_schema(*, include_b1=False, include_b2=False, include_b3=False, include_maintenance=False, include_aux=False, b2_production=False, include_gate=True):
    tables,triggers,aux={},{},{}
    steps=(*migrations._V1,*migrations._V2,*migrations._V3,*migrations._V4,*migrations._V5,*migrations._V6,
           *prep_schema._STEPS,*pub_schema._STEPS,*prod_schema._STEPS)
    if include_gate:
        steps += gate._OBJECTS
    if include_b1:
        from agentic_rag.registry.source_roots import _PROD_OBJECTS
        steps += _PROD_OBJECTS
    if include_b2:
        from agentic_rag.registry.link_snapshots import _OBJECTS, _PROD_OBJECTS
        steps += _PROD_OBJECTS if b2_production else _OBJECTS
    if include_b3:
        from agentic_rag.registry.version_roots import _OBJECTS
        steps += _OBJECTS
    if include_maintenance:
        from agentic_rag.registry.session_maintenance import _OBJECTS
        steps += _OBJECTS
    for sql in steps:
        create=re.match(r'CREATE (TABLE|TRIGGER) ([A-Za-z_][A-Za-z0-9_]*)\b',sql,re.I)
        drop=re.match(r'DROP TRIGGER ([A-Za-z_][A-Za-z0-9_]*)\b',sql,re.I)
        if create:(tables if create[1].upper()=='TABLE' else triggers)[create[2]]=sql
        elif drop:triggers.pop(drop[1],None)
        extra=re.match(r'CREATE (?:UNIQUE )?(INDEX|VIEW) ([A-Za-z_][A-Za-z0-9_]*)\b',sql,re.I)
        remove=re.match(r'DROP (INDEX|VIEW) ([A-Za-z_][A-Za-z0-9_]*)\b',sql,re.I)
        if extra:aux[(extra[1].lower(),extra[2])]=sql
        elif remove:aux.pop((remove[1].lower(),remove[2]),None)
    return (tables,triggers,aux) if include_aux else (tables,triggers)


def _blockers(db,kb_id):
    # An expired lease can never be used again, even if its owner was killed
    # before closing it. If the clock moved backwards, trust no expiry.
    now=time.time_ns()//1000
    rolled_back=now<db.execute('SELECT last_seen FROM session_clock WHERE singleton=1').fetchone()[0]
    return {
        'active_sessions':db.execute("SELECT count(*) FROM query_sessions WHERE kb_id=? AND state='active' AND (? OR expires_at>?)",(kb_id,int(rolled_back),now)).fetchone()[0],
        'unsettled_changesets':db.execute("SELECT count(*) FROM change_sets WHERE kb_id=? AND state NOT IN ('committed','conflict','cancelled','expired')",(kb_id,)).fetchone()[0],
        'incomplete_publications':db.execute("""SELECT count(*) FROM pending_publications w JOIN change_sets c USING(kb_id,change_set_id)
            WHERE w.kb_id=? AND w.stage NOT IN ('activated','conflict') AND c.state NOT IN ('cancelled','expired')""",(kb_id,)).fetchone()[0],
        'legacy_workflows':db.execute('SELECT count(*) FROM production_workflows WHERE kb_id=?',(kb_id,)).fetchone()[0],
    }


def _blocked(kb_id,blockers,task):
    """Refuse without closing admission: queries and updates keep working."""
    hints=[]
    if blockers['active_sessions']:hints.append('close the Web page or query session, or wait for it to expire')
    if blockers['unsettled_changesets']:hints.append(f'if no import is running, run: kb_admin cancel --kb {kb_id}')
    result={'status':'blocked','kb_id':kb_id,'blockers':blockers,'hints':hints}
    if task is not None:result['task_id']=task['task_id']
    return result


def _registry_identity(db,kb_id):
    objects,counts,receipts=scoped_registry_keys(db,kb_id)
    return {'head':PublicationRepositories(db).get_head(kb_id).model_dump(mode='json'),'objects':objects,
            'counts':counts,'session_operation_ids':receipts}


def _registry(prep,kb_id,namespace,cluster_uuid):
    with prep.pub.registry.connection() as db:
        db.execute('BEGIN');repo=PublicationRepositories(db);env=prep.pub._environment(repo)
        if env['namespace']!=namespace:raise DropError('Registry namespace mismatch')
        kb=repo.get_knowledge_base(kb_id);head=repo.get_head(kb_id)
        objects,counts,receipts=scoped_registry_keys(db,kb_id)
        blockers=_blockers(db,kb_id)
        assets=[dict(r) for r in db.execute('SELECT * FROM assets WHERE kb_id=? ORDER BY asset_id',(kb_id,))]
        rows=db.execute('''SELECT g.generation_id,g.physical_index_name,p.publication_id,p.manifest_sha256,
                  w.index_uuid,w.stage,c.state AS batch_state,v.environment,v.namespace,v.evidence_json
             FROM index_generations g LEFT JOIN publications p ON (g.kb_id,g.generation_id)=(p.kb_id,p.generation_id)
             LEFT JOIN pending_publications w ON (p.kb_id,p.publication_id)=(w.kb_id,w.publication_id)
             LEFT JOIN change_sets c ON (w.kb_id,w.change_set_id)=(c.kb_id,c.change_set_id)
             LEFT JOIN publication_validations v ON (p.kb_id,p.publication_id)=(v.kb_id,v.publication_id)
             WHERE g.kb_id=? ORDER BY g.physical_index_name''',(kb_id,)).fetchall()
        if db.execute('''SELECT 1 FROM index_definitions d WHERE d.kb_id=? AND NOT EXISTS
                (SELECT 1 FROM index_generations g WHERE g.kb_id=d.kb_id AND g.index_definition_id=d.index_definition_id) LIMIT 1''',(kb_id,)).fetchone():
            raise DropError('Index definition without verified generation blocks disposal')
        generations=[]
        for row in rows:
            if row['stage'] not in (None,'activated','conflict') and row['batch_state'] in ('cancelled','expired'):
                # Registered here, but its batch ended before activation: the index may be missing or unsealed.
                if prep.pub._load(repo,kb_id,row['publication_id']).generation.physical_index_name!=row['physical_index_name']:
                    raise DropError('Generation evidence differs')
                generations.append({'name':row['physical_index_name'],'uuid':row['index_uuid'],'generation_id':row['generation_id'],'abandoned':True})
                continue
            if row['stage'] not in ('activated','conflict') or row['environment']!='production' or row['namespace']!=namespace or not row['evidence_json']:
                raise DropError('Incomplete or unowned IndexGeneration blocks disposal')
            manifest=prep.pub._load(repo,kb_id,row['publication_id'])
            proof=ProductionIndexEvidence.model_validate_json(row['evidence_json'])
            from types import SimpleNamespace
            check_evidence(manifest,namespace,proof,environment='production',backend=SimpleNamespace(cluster_uuid=cluster_uuid,index_uuid=row['index_uuid']))
            if (proof.physical_index_name,proof.generation_id,proof.manifest_sha256)!=(row['physical_index_name'],row['generation_id'],row['manifest_sha256']):
                raise DropError('Generation evidence differs')
            generations.append({'name':row['physical_index_name'],'uuid':proof.index_uuid,'generation_id':row['generation_id']})
        prefix=prep.store._kb(kb_id)+'/'
        if db.execute('SELECT 1 FROM assets WHERE kb_id!=? AND substr(storage_ref,1,?)=? LIMIT 1',(kb_id,len(prefix),prefix)).fetchone():
            raise DropError('Another KB references the target asset directory')
        return {'head':head.model_dump(mode='json'),'objects':objects,'counts':counts,'session_operation_ids':receipts,
                'blockers':blockers,'assets':assets,'generations':generations}


def _files(store,kb_id,assets,*,compact_files=()):
    root=store._safe(store.root/store._kb(kb_id));prefix=store._kb(kb_id)+'/'
    if not root.is_dir():raise DropError('KB asset directory missing')
    allowed=set()
    for row in assets:
        ref=AssetRef(kb_id=kb_id,asset_id=row['asset_id'],sha256=row['sha256'],storage_ref=row['storage_ref'])
        _,kind,path=store._resolve(kb_id,ref);store.verify_asset(kb_id,ref);allowed.add(ref.storage_ref)
        if kind!='source':allowed.add(store._claim_path(ref).relative_to(store.root).as_posix())
    allowed.update(compact_files)
    files=[];dirs=[]
    def walk_error(exc):raise DropError('Asset directory cannot be enumerated') from exc
    for directory,subdirs,names in os.walk(root,followlinks=False,onerror=walk_error):
        d=store._safe(Path(directory));dirs.append(d.relative_to(store.root).as_posix())
        for name in subdirs:
            if not store._safe(d/name).is_dir():raise DropError('Unsafe asset directory')
        for name in names:
            path=store._safe(d/name);relative=path.relative_to(store.root).as_posix()
            info=path.lstat();content=store._read_file(path,limit=store.max_asset_bytes)
            if not relative.startswith(prefix) or (relative not in allowed and not relative.startswith(prefix+'work/')
                    and not store.wrote_unregistered(kb_id,relative,content)):
                raise DropError('Unknown file in KB directory: '+relative[len(prefix):])
            files.append({'path':relative,'device':info.st_dev,'inode':info.st_ino,'size':len(content),'sha256':digest(content)})
    if not allowed.issubset({x['path'] for x in files}):raise DropError('Registered asset or claim missing')
    return sorted(files,key=lambda x:x['path']),sorted(dirs,key=lambda x:(-x.count('/'),x))


def preview(prep,kb_id,confirm,*,namespace,cluster_uuid,url,_transport=None,_mock_b=False):
    from agentic_rag.kb_lifecycle import _id
    _id(kb_id)
    if confirm!=kb_id:raise DropError('Confirmation must exactly match KB ID')
    prep.pending._check_offline_paths()
    if _mock_b:
        _check_mock_b_scope(prep,_transport)
    with prep.pub.registry.connection() as db:
        db.execute('BEGIN')
        _schema_check(db,kb_id=kb_id,_mock_b=_mock_b,allow_no_gate=True)
        _verify_production_b2(db,prep,kb_id)
        compact_files=_check_b_roots(db,prep.store,kb_id)
    info=_registry(prep,kb_id,namespace,cluster_uuid)
    files,dirs=_files(prep.store,kb_id,info['assets'],compact_files=compact_files)
    index=IndexOwner(url,cluster_uuid,transport=_transport)
    try:
        by_prefix={}
        for row in info['generations']:
            names=by_prefix.setdefault(row['name'].rsplit('-g',1)[0]+'-g',set())
            if row.get('abandoned'):
                row['uuid']=index.abandoned_uuid(row['name'],row['uuid'])
                if row['uuid'] is None:continue
            elif not index.inspect(row['name'],row['uuid']):raise DropError('Index missing')
            names.add(row['name'])
        for prefix,names in by_prefix.items():
            if index.names(prefix)!=names:raise DropError('Unknown or missing index in KB namespace')
    finally:index.close()
    result={'kb_id':kb_id,'namespace':namespace,'cluster_uuid':cluster_uuid,'head':info['head'],
            'objects':info['objects'],'counts':info['counts'],'session_operation_ids':info['session_operation_ids'],
            'blockers':info['blockers'],'generations':info['generations'],'files':files,'directories':dirs,
            'asset_count':len(info['assets']),'asset_bytes':sum(x['size'] for x in files)}
    if _mock_b:result['isolation']='mock-b-v1'
    return result


def _check_mock_b_scope(prep, transport):
    from agentic_rag.config import checked_local_path
    from agentic_rag.storage_paths import PROJECT_ROOT
    if type(transport) is not httpx.MockTransport or prep.pub._mode != 'production':
        raise DropError('B extension Drop requires isolated HTTP MockTransport')
    checked_local_path(PROJECT_ROOT/'codex',prep.pub.registry.path)
    checked_local_path(PROJECT_ROOT/'codex',prep.store.root)


def _check_b_roots(db,store,kb_id):
    """Check root ownership and, when present, inventory verified Compact copies."""
    import stat
    from agentic_rag.registry.source_roots import bound_root
    from agentic_rag.registry.offline_cleanup import verified_compact_source_files
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='b1_source_roots'").fetchone():
        return ()
    target=store._safe(store.root/store._kb(kb_id))
    selected=()
    for row in db.execute('SELECT kb_id,root_id FROM b1_source_roots'):
        root=bound_root(db,row['kb_id'],row['root_id'])
        if root.is_relative_to(target) or target.is_relative_to(root):
            owned=store._safe(target/'compact_source')
            if row['kb_id']!=kb_id or root!=owned:
                raise DropError('Source root overlaps target asset directory')
            observed=[]
            def walk_error(exc):raise DropError('Compact directory cannot be enumerated') from exc
            for directory,subdirs,names in os.walk(root,followlinks=False,onerror=walk_error):
                d=store._safe(Path(directory))
                for name in subdirs:
                    if not stat.S_ISDIR(store._safe(d/name).lstat().st_mode):
                        raise DropError('Invalid Compact directory')
                for name in names:
                    path=store._safe(d/name);before=path.lstat()
                    if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1:
                        raise DropError('Invalid Compact file')
                    data=store._read_file(path,limit=store.max_asset_bytes);after=path.lstat()
                    if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns):
                        raise DropError('Compact file changed during inventory')
                    observed.append({'storage_ref':path.relative_to(store.root).as_posix(),'sha256':digest(data)})
            selected=tuple(verified_compact_source_files(db,store,kb_id,observed))
    return selected


def _verify_production_b2(db,prep,kb_id):
    """Bind revision-2 B2 snapshots to their verified immutable v2 manifests."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='b2_link_schema'").fetchone():
        return
    if db.execute('SELECT revision FROM b2_link_schema').fetchone()[0] != 2:
        return
    from agentic_rag.publication.manifest_v2 import PublicationManifestV2
    repo=PublicationRepositories(db)
    for row in db.execute('SELECT publication_id,manifest_sha256,payload_json FROM b2_link_snapshots WHERE kb_id=?',(kb_id,)):
        payload=json.loads(row['payload_json'])
        manifest=prep.pub._load(repo,kb_id,row['publication_id'])
        if (not isinstance(manifest,PublicationManifestV2) or manifest.sha256!=row['manifest_sha256']
                or payload.get('root_id')!=manifest.source_root_id
                or payload.get('links')!=[relation.model_dump(mode='json') for relation in manifest.relations]):
            raise DropError('Production B2 snapshot differs from published relation selection')


def _schema_check(db, *, kb_id=None, _mock_b=False, allow_no_gate=False):
    """Verify the complete known production schema and B ownership."""
    from agentic_rag.registry.offline_disposal_rehearsal import _checked_b_extensions
    from agentic_rag.registry import version_roots
    if not kb_id:
        raise DropError('Target KB identity required for schema validation')
    has_b1,has_b2,has_b3,has_maintenance=_checked_b_extensions(db,kb_id)
    has_gate=gate.verify(db)
    if not has_gate and not allow_no_gate:
        raise DropError('Production Drop journal is not installed')
    if has_b3:
        invalid=db.execute("""SELECT 1 FROM b3_version_roots p
            LEFT JOIN b1_source_roots r ON r.kb_id=p.kb_id
            LEFT JOIN document_versions v ON (v.kb_id,v.document_id,v.version_id)=(p.kb_id,p.document_id,p.version_id)
            LEFT JOIN documents d ON (d.kb_id,d.document_id)=(p.kb_id,p.document_id)
            WHERE r.root_id IS NULL OR r.root_id!=p.root_id OR v.source_sha256 IS NULL
               OR v.source_sha256!=p.source_sha256 OR d.source_locator IS NULL
               OR d.source_locator!=p.source_locator LIMIT 1""").fetchone()
        if invalid:
            raise DropError('Invalid global version-root ownership')
    expected_tables,expected_triggers,expected_aux=_expected_schema(include_b1=has_b1,include_b2=has_b2,
        include_b3=has_b3,include_maintenance=has_maintenance,include_aux=True,include_gate=has_gate,
        b2_production=has_b2 and db.execute('SELECT revision FROM b2_link_schema').fetchone()[0]==2)
    tables=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
    triggers=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    aux={(r[0],r[1]):r[2] for r in db.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('index','view') AND sql IS NOT NULL")}
    if (tables,triggers,aux)!=(expected_tables,expected_triggers,expected_aux):
        raise DropError('Unknown Registry schema, index, view or trigger definitions')
    migrations.check_current(db)
    if not prep_schema.preparation_enabled(db) or db.execute('PRAGMA foreign_key_check').fetchone():
        raise DropError('Registry integrity check failed')
    return has_b1,has_b2,has_b3,has_maintenance


def _delete_registry(prep,kb_id,task_id,plan,*,_mock_b=False):
    targets=tuple(x for x in _TARGET_TABLES if x!='offline_drop_gates')
    with prep.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        _schema_check(db,kb_id=kb_id,_mock_b=_mock_b)
        _verify_production_b2(db,prep,kb_id)
        _check_b_roots(db,prep.store,kb_id)
        from agentic_rag.registry.offline_disposal_rehearsal import _checked_b_extensions
        _,b2,b3,maintenance=_checked_b_extensions(db,kb_id)
        targets=tuple(name for yes,name in ((b3,'b3_version_roots'),(b2,'b2_link_snapshots'),(maintenance,'b3_maintenance')) if yes)+targets
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='b1_root_schema'").fetchone():
            targets=(*targets[:-1], 'b1_source_roots', targets[-1])
        task=db.execute('SELECT * FROM r2a8_drop_tasks WHERE task_id=?',(task_id,)).fetchone()
        if task is None or task['state']!='planned' or digest(task['plan_json'].encode())!=task['plan_sha256'] or json.loads(task['plan_json'])!=plan:
            raise DropError('Drop plan identity differs')
        if any(_blockers(db,kb_id).values()):raise DropError('Active sessions or unsettled work block disposal')
        if any(value!=plan[key] for key,value in _registry_identity(db,kb_id).items()):
            raise DropError('Registry changed after inventory')
        prefix=prep.store._kb(kb_id)+'/'
        if db.execute('SELECT 1 FROM assets WHERE kb_id!=? AND substr(storage_ref,1,?)=? LIMIT 1',(kb_id,len(prefix),prefix)).fetchone():
            raise DropError('Another KB references target assets')
        before=[tuple(r) for r in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
        selected=[(r['name'],r['sql']) for r in db.execute("SELECT name,tbl_name,sql FROM sqlite_master WHERE type='trigger'")
                  if r['tbl_name'] in targets and re.search(r'\b(?:BEFORE|AFTER|INSTEAD OF)\s+DELETE\s+ON\b',r['sql'],re.I)]
        for name,_ in selected:db.execute('DROP TRIGGER "'+name+'"')
        db.execute('PRAGMA defer_foreign_keys=ON')
        for table in targets:
            if table=='session_operations':db.execute('DELETE FROM session_operations WHERE session_id IN (SELECT session_id FROM query_sessions WHERE kb_id=?)',(kb_id,))
            else:db.execute('DELETE FROM "'+table+'" WHERE kb_id=?',(kb_id,))
        if db.execute('PRAGMA foreign_key_check').fetchone():raise DropError('Other Registry records still reference the KB')
        for _,sql in selected:db.execute(sql)
        after=[tuple(r) for r in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
        if before!=after or db.execute('PRAGMA foreign_keys').fetchone()[0]!=1:raise DropError('Registry schema restoration failed')
        _schema_check(db,kb_id=kb_id,_mock_b=_mock_b)
        changed=db.execute("UPDATE r2a8_drop_tasks SET state='registry_deleted' WHERE task_id=? AND state='planned'",(task_id,))
        if changed.rowcount!=1:raise DropError('Drop task changed')
        db.commit()


def execute(prep,kb_id,confirm,*,namespace,cluster_uuid,url,_transport=None,_fault=None,_mock_b=False):
    from agentic_rag.kb_lifecycle import _id
    _id(kb_id)
    if confirm!=kb_id:raise DropError('Confirmation must exactly match KB ID')
    prep.pending._check_offline_paths()
    if _mock_b:_check_mock_b_scope(prep,_transport)
    with prep.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        gate.install(db);_schema_check(db,kb_id=kb_id,_mock_b=_mock_b)
        _verify_production_b2(db,prep,kb_id)
        _check_b_roots(db,prep.store,kb_id)
        if (db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?',(kb_id,)).fetchone() is None
                and db.execute("SELECT 1 FROM r2a8_drop_tasks WHERE kb_key=? AND state!='complete'",(kb_id,)).fetchone() is None):
            completed=db.execute("SELECT * FROM r2a8_drop_tasks WHERE kb_key=? AND state='complete'",(kb_id,)).fetchall()
            if len(completed)!=1:
                raise DropError('No unambiguous completed Drop receipt')
            receipt=completed[0]
            if ((receipt['namespace'],receipt['cluster_uuid'])!=(namespace,cluster_uuid)
                    or not receipt['plan_json'] or digest(receipt['plan_json'].encode())!=receipt['plan_sha256']):
                raise DropError('Completed Drop receipt identity differs')
            plan=json.loads(receipt['plan_json'])
            if (plan.get('kb_id'),plan.get('namespace'),plan.get('cluster_uuid'))!=(kb_id,namespace,cluster_uuid):
                raise DropError('Completed Drop receipt binding differs')
            if plan.get('isolation')=='mock-b-v1' and not _mock_b:
                raise DropError('Mock B Drop receipt requires isolated HTTP MockTransport')
            db.commit()
            return {'status':'deleted','kb_id':kb_id,'task_id':receipt['task_id']}
        # Resume only a Drop that already closed this KB. A new one stays
        # uncommitted here, so a refusal below leaves the KB fully usable.
        task=db.execute("SELECT 1 FROM r2a8_drop_tasks WHERE kb_key=? AND state!='complete'",(kb_id,)).fetchone()
        if task is not None:task=gate.close(db,kb_id,namespace,cluster_uuid)
        blockers=_blockers(db,kb_id) if task is None or task['state']!='registry_deleted' else {}
    if any(blockers.values()):return _blocked(kb_id,blockers,task)
    if task is None or task['state']=='blocked':
        plan=preview(prep,kb_id,confirm,namespace=namespace,cluster_uuid=cluster_uuid,url=url,_transport=_transport,_mock_b=_mock_b)
        if any(plan['blockers'].values()):return _blocked(kb_id,plan['blockers'],task)
        raw=canonical(plan).decode('utf-8')
        with prep.pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE');gate.install(db)
            if any(_blockers(db,kb_id).values()):raise DropError('Work became active during inventory')
            if any(value!=plan[key] for key,value in _registry_identity(db,kb_id).items()):
                raise DropError('Registry changed during inventory; nothing was closed, run Drop again')
            # Closing admission and saving the verified plan are one commit.
            task_id=gate.close(db,kb_id,namespace,cluster_uuid)['task_id']
            changed=db.execute("UPDATE r2a8_drop_tasks SET plan_json=?,plan_sha256=?,state='planned' WHERE task_id=? AND state='blocked'",(raw,digest(raw.encode()),task_id))
            if changed.rowcount!=1:raise DropError('Drop task changed during inventory')
            db.commit()
        state='planned'
    else:task_id,state=task['task_id'],task['state']
    with prep.pub.registry.connection() as db:
        task=db.execute('SELECT * FROM r2a8_drop_tasks WHERE task_id=?',(task_id,)).fetchone()
        if task is None or not task['plan_json'] or digest(task['plan_json'].encode())!=task['plan_sha256']:raise DropError('Drop plan checksum mismatch')
        plan=json.loads(task['plan_json'])
    if plan.get('isolation') == 'mock-b-v1' and not _mock_b:
        raise DropError('Mock B Drop receipt requires isolated HTTP MockTransport')
    if state=='planned':
        fresh=preview(prep,kb_id,confirm,namespace=namespace,cluster_uuid=cluster_uuid,url=url,_transport=_transport,_mock_b=_mock_b)
        if fresh!=plan:raise DropError('Resources changed after inventory')
        _delete_registry(prep,kb_id,task_id,plan,_mock_b=_mock_b)
    try:
        if _fault:_fault('after_registry_commit')
        index=IndexOwner(url,cluster_uuid,transport=_transport)
        try:
            for row in plan['generations']:
                if row['uuid'] is None:continue
                index.delete(row['name'],row['uuid'],sealed=not row.get('abandoned'))
                if _fault:_fault('after_index_delete')
        finally:index.close()
        root=prep.store._safe(prep.store.root/prep.store._kb(kb_id))
        for row in plan['files']:
            path=prep.store._safe(prep.store.root/row['path'])
            if not path.is_relative_to(root) or path==root:raise DropError('Asset path outside target KB')
            if not path.exists():continue
            info=path.lstat();data=prep.store._read_file(path,limit=prep.store.max_asset_bytes)
            if (info.st_dev,info.st_ino,len(data),digest(data))!=(row['device'],row['inode'],row['size'],row['sha256']):raise DropError('Asset identity changed')
            path.unlink()
            if _fault:_fault('after_file_delete')
        for relative in plan['directories']:
            path=prep.store._safe(prep.store.root/relative)
            if not path.is_relative_to(root):raise DropError('Directory outside target KB')
            if path.exists():path.rmdir()
        with prep.pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE');gate.verify(db)
            changed=db.execute("UPDATE r2a8_drop_tasks SET state='complete' WHERE task_id=? AND state='registry_deleted'",(task_id,))
            if changed.rowcount!=1:raise DropError('Drop task changed during cleanup')
            db.commit()
        return {'status':'deleted','kb_id':kb_id,'task_id':task_id}
    except Exception as exc:
        return {'status':'partial','kb_id':kb_id,'task_id':task_id,'error':f'{type(exc).__name__}: {exc}','retry':'repeat the same drop command'}
