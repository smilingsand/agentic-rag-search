"""R2a-2 uses only temporary SQLite, immutable local assets and OfflineBackend."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib import metadata
from dataclasses import replace
import sqlite3
import time
from zipfile import ZipFile

import pytest

from agentic_rag.assets import AssetIntegrityError
from agentic_rag.domain.contracts import Document, KnowledgeBase
from agentic_rag.indexing.pending_candidate import build_candidate_spec, verify_candidate_spec
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.ingestion.parsers import LocalTextParser
from agentic_rag.ingestion.pending_c import PendingCPreparation
from agentic_rag.publication.manifest import digest
from agentic_rag.query import QueryApplication
from agentic_rag.registry import RegistryConflict, migrations
from agentic_rag.registry import pending_preparation_schema as schema
from agentic_rag.registry.pending import PendingService, current_snapshot
from agentic_rag.sessions import SessionService
from test_m2_a_publication import forbid_network, index, platform, request, select, test_service


@pytest.fixture
def prep(platform):
    pub, _ = test_service(platform)
    with platform.registry.transaction() as repo:
        for kb in ('c','other'):
            repo.create_knowledge_base(KnowledgeBase(kb_id=kb, name=kb, status='active', config_revision='1'))
    return PendingCPreparation(PendingService(pub, ttl_us=3_600_000_000))


def content(name, data, profile='markdown'):
    return dict(action='insert', name=name, source_sha256=digest(data), processing_profile=profile)


def batch(p, changes, kb='c'):
    cs = p.pending.register(kb, expected_head=p.pub.get_head(kb), changes=changes)
    p.enable(kb, cs)
    return cs


def finish(p, cs, path, data, kb='c'):
    path.write_bytes(data)
    first = p.work_item(kb, cs, path.name)
    second = p.capture_source(first, path)
    p.parse_item(second)
    return first.document_id


def dump(platform):
    with platform.registry.connection() as db:
        return tuple(db.iterdump())


def state(p, cs, name):
    with p.read_batch('c', cs) as (_, b):
        item = next(i.row for i in b.items.values() if i.change.name == name)
        return (item['item_state'], item['new_version_id'], item['new_revision_id'], b.header['revision'])


def test_exact_extension_migration_and_rollback(prep, platform, monkeypatch):
    cs = prep.pending.register('c', expected_head=prep.pub.get_head('c'), changes=[content('x.md', b'x')])
    before = dump(platform)
    with prep.pending._writer('c', cs) as (db, _):
        def deny_stamp(action, table, *unused):
            return sqlite3.SQLITE_DENY if (action, table) == (sqlite3.SQLITE_INSERT,
                'pending_preparation_migrations') else sqlite3.SQLITE_OK
        db.set_authorizer(deny_stamp)
        with pytest.raises(sqlite3.DatabaseError):
            schema.install_preparation(db)
        db.set_authorizer(None)
        # Even catching the exception inside the outer transaction restores the exact V6.
        assert tuple(db.iterdump()) == before
    prep.enable('c', cs)
    after = dump(platform)
    prep.enable('c', cs)
    assert dump(platform) == after
    pin = prep.work_item('c', cs, 'x.md')
    with platform.registry.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 6
        assert schema.EXTENSION_SHA256 == 'da792a5725bf3e7f452fa1b5de3481da5ce20de416b8b156cb12da0a28aba417'
        assert tuple(db.execute('SELECT * FROM pending_preparation_migrations').fetchone()) == (
            1, schema.BASE_SHA256, schema.EXTENSION_SHA256)
        assert schema.BASE_SHA256 == db.execute('SELECT checksum FROM schema_migrations WHERE version=6').fetchone()[0]
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        for sql in ("UPDATE change_items SET item_state='ready'", "UPDATE change_items SET new_version_id='fake'",
                    "UPDATE change_sets SET revision=revision+1", 'DELETE FROM pending_preparation_migrations'):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute(sql)
    with prep.pending._writer('c', cs) as (db, _):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE change_sets SET revision=revision+1')
    with monkeypatch.context() as m:
        m.setattr(schema, 'EXTENSION_SHA256', '0' * 64)
        with pytest.raises(migrations.RegistrySchemaError):
            prep.enable('c', cs)
    assert dump(platform) == after
    prep.pending.cancel('c', cs, expected_revision=pin.revision)


def test_no_active_batch_retries_and_explicit_result(prep, platform, tmp_path, monkeypatch):
    value = b'# immutable\n'
    name = 'first.md'
    cs = batch(prep, [content(name, value), content('bad.md', b' ')])
    path = tmp_path / name
    pin = prep.work_item('c', cs, name)
    path.write_bytes(b'wrong')
    with pytest.raises(RegistryConflict, match='hash'):
        prep.capture_source(pin, path)
    assert state(prep, cs, name) == ('failed',None,None,1)
    path.write_bytes(value)
    with pytest.raises(RegistryConflict, match='ticket'):
        prep.capture_source(pin, path)
    pin = prep.capture_source(prep.work_item('c', cs, name), path)
    path.write_bytes(b'changed after capture')
    original = LocalTextParser.parse
    with monkeypatch.context() as m:
        m.setattr(LocalTextParser, 'parse', lambda self, src: replace(original(self, src), config_fingerprint='f'*64))
        with pytest.raises(RegistryConflict, match='profile'):
            prep.parse_item(pin)
    assert state(prep, cs, name)[:3] == ('failed','v-' + digest(value),None)
    prep.parse_item(prep.work_item('c', cs, name))
    with pytest.raises(RegistryConflict, match='Every item'):
        build_candidate_spec(prep, 'c', cs)
    bad = tmp_path / 'bad.md'
    bad.write_bytes(b' ')
    bad_pin = prep.capture_source(prep.work_item('c', cs, bad.name), bad)
    with pytest.raises(ValueError):
        prep.parse_item(bad_pin)
    assert state(prep, cs, bad.name)[0] == 'failed'
    with pytest.raises(RegistryConflict, match='Every item'):
        build_candidate_spec(prep, 'c', cs)
    assert current_snapshot(prep.pub, 'c').documents == ()

    batch(prep, [content('unparsed.md', value)])
    other = batch(prep, [content('other.md', value)])
    doc = finish(prep, other, tmp_path / 'other.md', value)
    spec = build_candidate_spec(prep, 'c', other)
    assert spec.base.revision == 0 and spec.base_manifest_sha256 is None
    assert [e.document.document_id for e in spec.entries] == [doc]
    assert spec.entries[0].version.source_sha256 == digest(value)
    assert len(spec.selections) == 1
    with platform.registry.connection() as db:
        for table in ('publications','index_generations','publication_validations','activation_operations'):
            assert not db.execute(f'SELECT 1 FROM {table}').fetchone()


def legacy_doc(p, name, revision='old'):
    return register_c_document(p, document=Document(kb_id='c', document_id=name, source_locator=name+'.md'),
        version_id='v1', revision_id=revision, source=('# '+name).encode(), extension='md').registered


def publish_base(p, items, number=1):
    _, gen = index(p.pub, number=number)
    pid = 'p'+str(number)
    p.pub.prepare(kb_id='c', publication_id=pid, generation_id=gen.generation_id,
                  expected_head=p.pub.get_head('c'), selections=tuple(select(i) for i in items))
    manifest = p.pub.get_manifest('c', pid)
    p.pub._backend.build(manifest)
    p.pub.validate('c', pid)
    p.pub.activate(request(manifest, 'activate'+str(number)))
    return manifest


def old_change(doc, action, data=None):
    result = dict(action=action, name=doc+'.md', expected=dict(
        version=dict(kb_id='c', document_id=doc, version_id='v1'), revision_id='old'))
    if action == 'update':
        result.update(source_sha256=digest(data), processing_profile='markdown')
    return result


def test_mixed_full_candidate_preserves_baseline_query_and_explicit_revision(prep, platform, tmp_path):
    docs = [legacy_doc(platform, name) for name in ('edit','drop','keep')]
    first = publish_base(prep, docs)
    query = QueryApplication.open(SessionService.for_offline_tests(platform.registry, platform.store, prep.pub._backend),
                                  kb_id='c', ttl_seconds=600)
    before = current_snapshot(prep.pub, 'c')
    old_read = query.repository.get_markdown('edit')
    data = b'# edit'
    cs = batch(prep, [old_change('edit','update',data),old_change('drop','delete'),content('new.md',b'new')])
    finish(prep, cs, tmp_path / 'edit.md', data)
    new_doc = finish(prep, cs, tmp_path / 'new.md', b'new')
    prep.parse_item(prep.work_item('c', cs, 'drop.md'))
    # Another registered revision on this same Source must never replace the selected one.
    legacy_doc(platform, 'edit', revision='zzz-later')
    selected = state(prep, cs, 'edit.md')
    spec = build_candidate_spec(prep, 'c', cs)
    entries = {e.document.document_id:e for e in spec.entries}
    assert entries.keys() == {'edit',new_doc,'keep'}
    assert entries['keep'] == next(e for e in first.entries if e.document.document_id=='keep')
    assert entries['edit'].version.ref.version_id == selected[1] == 'v1'
    assert entries['edit'].revision.revision_id == selected[2] and selected[2] not in ('old','zzz-later')
    assert entries['edit'].units[0].ref.content_revision_id == selected[2]
    assert spec.base_manifest_sha256 == first.sha256 and spec.base == before.head
    verify_candidate_spec(prep, 'c', cs, spec)
    with pytest.raises(RegistryConflict, match='complete verified'):
        verify_candidate_spec(prep, 'c', cs, spec.model_copy(update={'entries':spec.entries[:-1]}))
    assert current_snapshot(prep.pub, 'c') == before
    assert query.repository.get_markdown('edit') == old_read and query.repository.get_markdown('drop').text
    query.close()
    # Legitimate old publisher switches HEAD. No generated spec/token may silently rebase.
    late_cs = batch(prep, [content('late.md',b'late')])
    late = prep.work_item('c',late_cs,'late.md')
    publish_base(prep, [docs[2]], 2)
    with pytest.raises(RegistryConflict, match='HEAD'):
        prep.capture_source(late,tmp_path/'late.md')
    with pytest.raises(RegistryConflict, match='HEAD'):
        verify_candidate_spec(prep,'c',cs,spec)
    prep.pending.cancel('c',cs,expected_revision=spec.header_revision)
    fresh = batch(prep,[content('drop.md',b'reinsert')])
    fresh_doc = finish(prep,fresh,tmp_path/'drop.md',b'reinsert')
    assert fresh_doc != 'drop'
    assert {e.document.document_id for e in build_candidate_spec(prep,'c',fresh).entries} == {'keep',fresh_doc}


def test_changed_source_links_expected_version_and_rejects_empty(prep, platform, tmp_path):
    first = publish_base(prep,[legacy_doc(platform,'a')])
    cs = batch(prep,[old_change('a','update',b'# new')])
    finish(prep,cs,tmp_path/'a.md',b'# new')
    entry = build_candidate_spec(prep,'c',cs).entries[0]
    assert entry.version.previous_version_id == 'v1' and entry.version.source_sha256 == digest(b'# new')
    assert entry.version.ref != first.entries[0].version.ref
    (platform.store.root / entry.derived_assets[0].ref.storage_ref).write_bytes(b'corrupt synthetic copy')
    with pytest.raises(AssetIntegrityError):
        build_candidate_spec(prep,'c',cs)
    prep.pending.cancel('c',cs,expected_revision=2)
    cs = batch(prep,[old_change('a','delete')])
    prep.parse_item(prep.work_item('c',cs,'a.md'))
    with pytest.raises(RegistryConflict,match='Empty'):
        build_candidate_spec(prep,'c',cs)
    assert prep.pub.get_head('c').active_publication_id == first.publication_id


def test_names_kb_tickets_and_late_workers(prep, platform, tmp_path, monkeypatch):
    data = b'# test'
    cs = batch(prep,[content('a.md',data),content('b.md',data)])
    with pytest.raises(RegistryConflict):
        batch(prep,[content('A.md',data)])
    other = batch(prep,[content('a.md',data)],kb='other')
    a = prep.work_item('c',cs,'a.md')
    b = prep.work_item('c',cs,'b.md')
    path = tmp_path/'a.md'
    path.write_bytes(data)
    for forged in (a.model_copy(update={'kb_id':'other','change_set_id':other}),
                   a.model_copy(update={'document_id':b.document_id,'name':b.name})):
        with pytest.raises(RegistryConflict):
            prep.capture_source(forged,path)
    a = prep.capture_source(a,path)
    with pytest.raises(RegistryConflict,match='ticket'):
        prep.capture_source(b,tmp_path/'b.md')
    original = LocalTextParser.parse
    def cancel_inflight(parser, snapshot):
        prep.pending.cancel('c',cs,expected_revision=a.revision)
        return original(parser, snapshot)
    with monkeypatch.context() as patch:
        patch.setattr(LocalTextParser,'parse',cancel_inflight)
        with pytest.raises(RegistryConflict):
            prep.parse_item(a)
    with platform.registry.connection() as db:
        assert not db.execute('SELECT 1 FROM processing_revisions').fetchone()
        assert not db.execute('SELECT 1 FROM change_items WHERE reservation_held=1 AND kb_id="c"').fetchone()
    replacement = batch(prep,[content('a.md',data)])
    assert prep.work_item('c',replacement,'a.md').document_id != a.document_id
    with pytest.raises(RegistryConflict):
        prep.parse_item(a)
    pin = prep.work_item('other',other,'a.md')
    deadline = time.time_ns()+4_000_000_000_000
    with monkeypatch.context() as patch:
        patch.setattr(time,'time_ns',lambda:deadline)
        with pytest.raises(RegistryConflict,match='expired'):
            prep.capture_source(pin,path)
    assert current_snapshot(prep.pub,'other').documents == ()


def test_two_workers_same_ticket_one_result(prep, platform, tmp_path):
    path = tmp_path/'a.md'
    path.write_bytes(b'a')
    cs = batch(prep,[content(path.name,b'a')])
    pin = prep.work_item('c',cs,path.name)
    def worker(_):
        try:
            return prep.capture_source(pin,path)
        except RegistryConflict:
            return None
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(worker,range(2)))
    assert sum(r is not None for r in results) == 1
    assert state(prep,cs,path.name) == ('staged','v-'+digest(b'a'),None,1)
    with platform.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM document_versions').fetchone()[0] == 1
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_docx_fallback_uses_registered_input(prep, tmp_path):
    path = tmp_path/'guide.docx'
    with ZipFile(path,'w') as z:
        z.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   '<w:body><w:p><w:r><w:t>Synthetic</w:t></w:r></w:p></w:body></w:document>')
    cs = batch(prep,[content(path.name,path.read_bytes(),'docx-fallback')])
    pin = prep.capture_source(prep.work_item('c',cs,path.name),path)
    path.unlink()
    prep.parse_item(pin)
    e = build_candidate_spec(prep,'c',cs).entries[0]
    assert e.revision.processor == 'legacy-docx-fallback'
    assert b'Synthetic' in prep.store.read_asset('c',e.units[0].ref.content_asset)


def test_result_registration_rolls_back_graph_item_and_revision(prep, platform, tmp_path, monkeypatch):
    path = tmp_path/'rollback.md'
    path.write_bytes(b'# prepared')
    cs = batch(prep,[content(path.name,path.read_bytes())])
    pin = prep.capture_source(prep.work_item('c',cs,path.name),path)
    before = dump(platform)
    writer = prep.pending._writer

    @contextmanager
    def inject(*args):
        with writer(*args) as (db, repo):
            db.set_authorizer(lambda op, table, col, dbname, trigger: sqlite3.SQLITE_DENY
                              if op == sqlite3.SQLITE_UPDATE and trigger == 'pending_result_revision_v1'
                              else sqlite3.SQLITE_OK)
            yield db, repo
    with monkeypatch.context() as m:
        m.setattr(prep.pending,'_writer',inject)
        with pytest.raises(sqlite3.DatabaseError):
            prep.parse_item(pin)
    assert dump(platform) == before
    prep.parse_item(pin)
    assert build_candidate_spec(prep,'c',cs).entries[0].version.source_sha256 == digest(b'# prepared')


def test_production_and_unrecognized_extension_fail_closed(platform, prep):
    from agentic_rag.assets import AssetStore
    from agentic_rag.publication.bootstrap import bootstrap_new_registry
    from agentic_rag.registry import Registry
    root = platform.registry.path.parent/'simulated-production'
    registry = Registry(root/'registry.sqlite3')
    bootstrap_new_registry(kb_id='c',namespace='a'*32,registry=registry,store=AssetStore(root),enabled=True)
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(migrations.RegistrySchemaError, match='offline-test'):
            schema.install_preparation(db)
        assert not schema.preparation_enabled(db)
    cs = prep.pending.register('c',expected_head=prep.pub.get_head('c'),changes=[content('a.md',b'a')])
    with platform.registry.connection() as db:
        db.execute('CREATE TRIGGER unknown_revision AFTER INSERT ON change_items BEGIN SELECT 1; END')
    before = dump(platform)
    with pytest.raises(migrations.RegistrySchemaError):
        prep.enable('c',cs)
    assert dump(platform) == before


def test_pinned_docling_native_pdf(prep, tmp_path, monkeypatch):
    from test_m3_a_docling_smoke import make_pdf
    try:
        installed = metadata.version('docling')
    except metadata.PackageNotFoundError:
        pytest.skip('Optional Docling runtime is unavailable')
    if installed != '2.148.0':
        pytest.skip('Exact Docling runtime is unavailable')
    for key in ('HF_HOME','TORCH_HOME','XDG_CACHE_HOME','MPLCONFIGDIR','NUMBA_CACHE_DIR'):
        monkeypatch.setenv(key,str(tmp_path/key))
    for key in ('HF_HUB_OFFLINE','TRANSFORMERS_OFFLINE','HF_HUB_DISABLE_TELEMETRY'):
        monkeypatch.setenv(key,'1')
    for key in ('TEMP','TMP'):
        monkeypatch.setenv(key,str(tmp_path))
    value = make_pdf()
    cs = batch(prep,[content('sample.pdf',value,'docling')])
    finish(prep,cs,tmp_path/'sample.pdf',value)
    entry = build_candidate_spec(prep,'c',cs).entries[0]
    assert entry.revision.processor == 'docling' and entry.revision.processor_version == installed
    assert b'Synthetic PDF text' in prep.store.read_asset('c',entry.units[0].ref.content_asset)


def test_composite_source_fk_still_rejects_scoped_writer_error(prep, platform, tmp_path):
    data = b'foreign source'
    other = batch(prep,[content('same.md',data)],kb='other')
    path = tmp_path/'same.md'
    path.write_bytes(data)
    prep.capture_source(prep.work_item('other',other,path.name),path)
    cs = batch(prep,[content(path.name,data)])
    pin = prep.work_item('c',cs,path.name)
    before = dump(platform)
    # Model an internal bug in a correctly scoped writer. The same version ID
    # exists, but only under another KB and doc. The composite FK must veto it.
    with pytest.raises(RegistryConflict) as failure:
        with prep._result(pin,'staged','v-'+digest(data)):
            pass
    assert isinstance(failure.value.__cause__,sqlite3.IntegrityError)
    assert 'FOREIGN KEY' in str(failure.value.__cause__)
    assert dump(platform) == before
