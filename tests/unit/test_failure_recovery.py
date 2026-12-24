"""A failed or interrupted batch must never leave a KB unusable or undroppable.

Synthetic Registries under codex/ and HTTP MockTransport only.
"""
from contextlib import closing
import json
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
from agentic_rag.pending_cli_workflow import cancel_unfinished, execute_batch, plan_delete, plan_inputs
from agentic_rag.production_drop import DropError, execute as drop, preview
from agentic_rag.publication.index_validation import ProductionIndexEvidence
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.query import QueryApplication
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry import production_drop_gate as gate
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.registry.publications import PublicationRepositories
from agentic_rag.sessions import SessionService
from test_default_production_cli import default_cli
from test_m2_a_publication import forbid_network
from test_r2a8_production_pending import http_state, prepare
from test_r2a8_production_registry import production

URL = 'http://127.0.0.1:9200'


@pytest.fixture
def kb(production, http_state):
    parent, marker, pub, prep = production
    state, original = http_state
    state['bulk_sizes'] = []

    def handler(request):
        name = request.url.path.strip('/')
        if request.method == 'DELETE':
            state['requests'].append(('DELETE', request.url.path))
            if state['indices'].pop(name, None) is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={'acknowledged': True})
        if request.url.path == '/_bulk':
            state['bulk_sizes'].append(len(request.content))
        if state.get('create_fails') and request.method == 'PUT' and '/' not in name:
            return httpx.Response(503, json={})
        return original.handle_request(request)

    transport = httpx.MockTransport(handler)
    scope = dict(namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], url=URL)
    backend = ProductionPendingBackend(prep, enabled=True, _transport=transport, **scope)
    workflow = PendingPublicationWorkflow(prep)

    def write(name, text):
        path = parent / name
        path.write_bytes(text if isinstance(text, bytes) else text.encode('utf-8'))
        return path

    def insert(*paths, action='insert'):
        return execute_batch(workflow, kb_id='demo', action=action, selection=paths)

    def sessions():
        head = pub.get_head('demo')
        with pub.registry.connection() as db:
            proof = ProductionIndexEvidence.model_validate_json(db.execute(
                'SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',
                ('demo', head.active_publication_id)).fetchone()[0])
        return SessionService.for_verified_publication(pub.registry, pub.store, kb_id='demo',
            publication_id=proof.publication_id, generation_id=proof.generation_id,
            index_uuid=proof.index_uuid, manifest_sha256=proof.manifest_sha256, **scope)

    yield SimpleNamespace(parent=parent, pub=pub, prep=prep, state=state, workflow=workflow, write=write,
        insert=insert, sessions=sessions,
        open=lambda ttl=600: QueryApplication.open(sessions(), kb_id='demo', ttl_seconds=ttl),
        drop=lambda: drop(prep, 'demo', 'demo', _transport=transport, **scope),
        preview=lambda: preview(prep, 'demo', 'demo', _transport=transport, **scope),
        names=lambda: sorted(r['source_locator'] for r in current_snapshot(pub, 'demo').documents),
        deleted=lambda: [path for method, path in state['requests'] if method == 'DELETE'], transport=transport)
    backend.close()


def drop_tasks(kb):
    with kb.pub.registry.connection() as db:
        if not gate.verify(db):
            return []
        return [r['state'] for r in db.execute('SELECT state FROM r2a8_drop_tasks')]


# --- failed batches release their names -------------------------------------------------

def test_one_unparseable_file_does_not_lock_the_batch(kb):
    good, bad = kb.write('good.md', '# good'), kb.write('bad.html', '<p></p>')
    failed = kb.insert(good, bad)
    assert failed['status'] == 'failed' and failed['stage'] == 'preparation'
    assert [i['status'] for i in failed['items']] == ['ready', 'failed']
    assert failed['released'] is True
    assert kb.pub.get_head('demo').active_publication_id is None
    kb.write('bad.html', '<p>repaired</p>')
    assert kb.insert(good, bad)['status'] == 'activated'
    assert kb.names() == ['bad.html', 'good.md']


def test_failed_index_build_keeps_active_and_can_be_retried(kb):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    before = kb.pub.get_head('demo')
    kb.state['partial'] = True
    path = kb.write('next.md', '# next')
    failed = kb.insert(path)
    assert failed['status'] == 'failed' and failed['stage'] == 'build' and failed['released'] is True
    assert 'M3AHTTPError' in failed['error'] and kb.pub.get_head('demo') == before
    kb.state['partial'] = False
    assert kb.insert(path)['status'] == 'activated'
    assert kb.names() == ['base.md', 'next.md']


def test_interrupted_batch_is_cancelled_without_touching_active(kb):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    before, path = kb.pub.get_head('demo'), kb.write('next.md', '# next')
    change = dict(action='insert', name='next.md', source_sha256=digest(b'# next'), processing_profile='markdown')
    abandoned = kb.prep.pending.register('demo', expected_head=before, changes=[change])
    with pytest.raises(RegistryConflict):
        kb.insert(path)
    assert cancel_unfinished(kb.prep.pending, 'demo') == [{'change_set_id': abandoned, 'state': 'cancelled'}]
    assert cancel_unfinished(kb.prep.pending, 'demo') == []
    assert kb.pub.get_head('demo') == before
    assert kb.insert(path)['status'] == 'activated'


def test_expired_batch_is_released_by_the_next_batch(kb):
    kb.prep.pending.ttl_us, normal = 1_000, kb.prep.pending.ttl_us
    change = dict(action='insert', name='late.md', source_sha256=digest(b'# late'), processing_profile='markdown')
    kb.prep.pending.register('demo', expected_head=kb.pub.get_head('demo'), changes=[change])
    kb.prep.pending.ttl_us = normal
    time.sleep(0.01)
    assert kb.insert(kb.write('late.md', '# late'))['status'] == 'activated'


def test_live_batch_of_another_process_is_not_released(kb):
    change = dict(action='insert', name='busy.md', source_sha256=digest(b'# busy'), processing_profile='markdown')
    cs = kb.prep.pending.register('demo', expected_head=kb.pub.get_head('demo'), changes=[change])
    with pytest.raises(RegistryConflict):
        kb.insert(kb.write('busy.md', '# busy'))
    with kb.pub.registry.connection() as db:
        assert db.execute('SELECT state FROM change_sets WHERE change_set_id=?', (cs,)).fetchone()[0] == 'open'


# --- a refused Drop leaves the KB open --------------------------------------------------

def test_blocked_drop_leaves_kb_queryable_and_writable(kb):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    app = kb.open()
    blocked = kb.drop()
    assert blocked['status'] == 'blocked' and blocked['blockers']['active_sessions'] == 1
    assert drop_tasks(kb) == [] and not kb.deleted()
    kb.open().close()
    assert kb.insert(kb.write('next.md', '# next'))['status'] == 'activated'
    app.close()
    assert kb.drop()['status'] == 'deleted' and not kb.state['indices']


def test_failed_inventory_leaves_kb_open(kb):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    index = next(iter(kb.state['indices'].values()))
    index['uuid'], saved = 'foreign-index', index['uuid']
    with pytest.raises(ValueError, match='UUID'):
        kb.drop()
    index['uuid'] = saved
    assert drop_tasks(kb) == [] and not kb.deleted()
    kb.open().close()
    assert kb.drop()['status'] == 'deleted'


def test_expired_session_of_a_killed_process_does_not_block_drop(kb, monkeypatch):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    kb.open(ttl=600)  # never closed
    assert kb.drop()['status'] == 'blocked'
    later = time.time_ns() + 601 * 1_000_000_000
    monkeypatch.setattr(time, 'time_ns', lambda: later)
    assert kb.drop()['status'] == 'deleted'


def test_kb_closed_by_an_older_release_can_still_be_cleaned(kb):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    change = dict(action='insert', name='x.md', source_sha256=digest(b'x'), processing_profile='markdown')
    kb.prep.pending.register('demo', expected_head=kb.pub.get_head('demo'), changes=[change])
    with kb.pub.registry.connection() as db:  # what execute() used to commit before checking
        db.execute('BEGIN IMMEDIATE')
        gate.close(db, 'demo', kb.workflow.backend.namespace, kb.workflow.backend.cluster_uuid)
        db.commit()
    assert kb.drop()['status'] == 'blocked' and drop_tasks(kb) == ['blocked']
    assert len(cancel_unfinished(kb.prep.pending, 'demo')) == 1
    assert kb.drop()['status'] == 'deleted' and drop_tasks(kb) == ['complete']


# --- Drop removes what abandoned batches left behind -------------------------------------

@pytest.mark.parametrize('failure', ['partial', 'create_fails', 'tamper', 'parse'])
def test_drop_cleans_up_after_a_failed_batch(kb, failure):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    if failure == 'parse':
        assert kb.insert(kb.write('next.html', '<p></p>'))['status'] == 'failed'
    else:
        kb.state[failure] = True
        assert kb.insert(kb.write('next.md', '# next'))['status'] == 'failed'
        kb.state[failure] = False
    assert len(kb.state['indices']) == (1 if failure in ('create_fails', 'parse') else 2)
    assert kb.drop()['status'] == 'deleted' and not kb.state['indices']
    assert not (kb.pub.store.root / kb.pub.store._kb('demo')).exists()


def _building_without_uuid(kb):
    """The process stopped after physical creation, before the UUID was recorded."""
    pin = prepare(kb.workflow, kb.parent, 'next.md', b'# next')
    backend, create = kb.workflow.backend, kb.workflow.backend.create

    def crash(target, spec):
        create(target, spec)
        raise KeyboardInterrupt
    backend.create = crash
    with pytest.raises(KeyboardInterrupt):
        kb.workflow.build(pin)
    del backend.create
    cancel_unfinished(kb.prep.pending, 'demo')
    return kb.state['indices'][pin.target.physical_index_name]


def test_drop_removes_an_index_whose_uuid_was_never_recorded(kb):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    _building_without_uuid(kb)
    assert [g.get('abandoned', False) for g in kb.preview()['generations']].count(True) == 1
    assert kb.drop()['status'] == 'deleted' and not kb.state['indices']


def test_drop_refuses_an_unrecorded_index_holding_foreign_documents(kb):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    _building_without_uuid(kb)['docs']['u-' + '0' * 64] = {'kb_id': 'someone-else', 'text': 'x'}
    with pytest.raises(ValueError, match='not owned'):
        kb.drop()
    assert drop_tasks(kb) == [] and not kb.deleted()
    kb.open().close()


def test_drop_refuses_an_abandoned_index_with_a_different_uuid(kb):
    assert kb.insert(kb.write('base.md', '# base'))['status'] == 'activated'
    kb.state['partial'] = True
    assert kb.insert(kb.write('next.md', '# next'))['status'] == 'failed'
    kb.state['partial'] = False
    next(i for i in kb.state['indices'].values() if not i['blocked'])['uuid'] = 'replaced'
    with pytest.raises(ValueError, match='UUID'):
        kb.drop()
    assert drop_tasks(kb) == [] and not kb.deleted()


def test_drop_after_a_publication_conflict(kb):
    first = prepare(kb.workflow, kb.parent, 'one.md', b'# one')
    second = prepare(kb.workflow, kb.parent, 'two.md', b'# two')
    kb.workflow.build(first)
    kb.workflow.build(second)
    assert kb.workflow.publish(first).status == 'activated'
    assert kb.workflow.publish(second).status == 'conflict'
    assert kb.drop()['status'] == 'deleted' and not kb.state['indices']


# --- index batches respect the request size limit ---------------------------------------

def test_batch_larger_than_one_request_is_published(kb):
    paths = [kb.write(f'd{i}.md', f'# doc {i}\n' + 'text line\n' * 60_000) for i in range(10)]
    result = kb.insert(*paths)
    assert result['status'] == 'activated', result
    assert len(kb.state['bulk_sizes']) >= 2 and max(kb.state['bulk_sizes']) <= 5 * 1024 * 1024
    assert len(kb.names()) == 10


def test_single_oversized_document_is_reported_before_indexing(kb):
    result = kb.insert(kb.write('small.md', '# small'), kb.write('huge.md', 'long line\n' * 600_000))
    assert result['status'] == 'failed' and result['stage'] == 'preparation'
    failed = [i for i in result['items'] if i['status'] == 'failed']
    assert [i['name'] for i in failed] == ['huge.md'] and '5 MiB' in failed[0]['error']
    assert not kb.state['indices'] and result['released'] is True


# --- public CLI ----------------------------------------------------------------------------

def test_public_cancel_command(default_cli):
    parent, root, state_path, run = default_cli
    assert run('new', '--kb', 'alpha')['status'] == 'created'
    assert run('cancel', '--kb', 'alpha') == {'status': 'nothing_to_cancel', 'kb_id': 'alpha', 'cancelled': []}
    path = parent / 'a.md'
    path.write_bytes(b'# alpha')
    state = json.loads(state_path.read_text(encoding='utf-8'))
    state_path.write_text(json.dumps({**state, 'partial': True}), encoding='utf-8')
    failed = run('insert', '--kb', 'alpha', '--file', str(path), expected=1)
    assert failed['released'] is True and failed['summary']['outcome'] == 'failed'
    state = json.loads(state_path.read_text(encoding='utf-8'))
    state_path.write_text(json.dumps({**state, 'partial': False}), encoding='utf-8')
    assert run('insert', '--kb', 'alpha', '--file', str(path))['status'] == 'activated'
    assert 'KB not found' in run('cancel', '--kb', 'missing', expected=2)
    assert 'Invalid default administrator action options' in run('cancel', '--kb', 'alpha', '--dry-run', expected=2)


def test_failed_first_import_of_a_site_can_be_retried(default_cli):
    """The first batch also binds the source root; its failure must not strand the KB."""
    parent, root, state_path, run = default_cli
    site = parent / 'site'
    (site / 'terms').mkdir(parents=True)
    (site / 'index.html').write_text('<head><title>T</title><meta charset="gb2312"></head>'
                                     '<h1>\u5ba2\u670d</h1><a href="terms/a.md">A</a>', encoding='gb18030')
    (site / 'terms' / 'a.md').write_bytes(b' ')
    insert = ('insert', '--kb', 'web', '--source-root', str(site), '--recursive')
    assert run('new', '--kb', 'web')['status'] == 'created'
    failed = run(*insert, expected=1)
    assert failed['released'] is True and failed['stage'] == 'preparation'
    (site / 'terms' / 'a.md').write_text('# Terms', encoding='utf-8')
    plain = parent / 'plain.md'
    plain.write_bytes(b'# plain')
    assert 'source root' in run('insert', '--kb', 'web', '--file', str(plain), expected=2)
    other = parent / 'other'
    other.mkdir()
    (other / 'b.md').write_bytes(b'# b')
    assert 'relocation' in run('insert', '--kb', 'web', '--source-root', str(other), '--recursive', expected=2)
    assert run(*insert)['status'] == 'activated'
    assert run('query', '--kb', 'web', '--text', '\u5ba2\u670d')['search']['total'] == 1
    assert run('list-docs', '--kb', 'web')['documents'] == ['index.html', 'terms/a.md']


def test_unfinished_first_import_of_a_site_names_the_way_out(production):
    from agentic_rag.publication.rooted_publication_guard import choose_production_relations
    parent, marker, pub, prep = production
    site = parent / 'site'
    site.mkdir()
    (site / 'a.md').write_bytes(b'# a')
    cs = prep.pending.register('demo', expected_head=pub.get_head('demo'), source_root=site, changes=[
        {'action': 'insert', 'name': 'a.md', 'source_sha256': digest(b'# a'), 'processing_profile': 'markdown'}])
    with pytest.raises(RegistryConflict, match='kb_admin cancel'):
        choose_production_relations(pub, 'demo', site)
    assert cancel_unfinished(prep.pending, 'demo') == [{'change_set_id': cs, 'state': 'cancelled'}]
    assert choose_production_relations(pub, 'demo', site) is True


# --- file names and addresses that are easy to misread --------------------------------------

def test_brackets_in_a_file_name_are_literal(kb):
    names = ['price [2024].md', 'price 2.md']
    for name in names:
        kb.write(name, '# ' + name)
    selected = plan_inputs('insert', [str(kb.parent / names[0])], allow_external=True)
    assert [path.name for path in selected] == [names[0]]
    assert kb.insert(*selected, kb.parent / names[1])['status'] == 'activated'
    assert plan_delete(kb.pub, 'demo', [names[0]])[1] == [names[0]]


def test_ipv6_loopback_address_is_usable(production, http_state):
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, enabled=True, _transport=transport, url='http://[::1]:9200',
                                       namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'])
    try:
        path = parent / 'a.md'
        path.write_bytes(b'# a')
        result = execute_batch(PendingPublicationWorkflow(prep), kb_id='demo', action='insert', selection=[path])
        assert result['status'] == 'activated', result
    finally:
        backend.close()


def test_final_index_check_does_not_block_other_writers(kb, monkeypatch):
    """Reading back an index can take seconds; the Registry must stay writable meanwhile."""
    checks, inspect = [], ProductionPendingBackend.inspect

    def watched(self, *args, **kwargs):
        with closing(sqlite3.connect(kb.pub.registry.path, timeout=.05, isolation_level=None)) as other:
            other.execute('BEGIN EXCLUSIVE')
            other.execute('ROLLBACK')
        checks.append(kwargs.get('sealed'))
        return inspect(self, *args, **kwargs)

    monkeypatch.setattr(ProductionPendingBackend, 'inspect', watched)
    result = kb.insert(kb.write('a.md', '# a'))
    assert result['status'] == 'activated', result
    assert checks == [False, True, True]


def test_evidence_replaced_during_the_final_check_is_rejected(kb, monkeypatch):
    kb.insert(kb.write('a.md', '# a'))
    active, inspect, calls = kb.pub.get_head('demo'), ProductionPendingBackend.inspect, []

    def different(self, *args, **kwargs):
        proof = inspect(self, *args, **kwargs)
        calls.append(proof)
        return proof.model_copy(update={'index_uuid': 'other'}) if len(calls) == 3 else proof

    monkeypatch.setattr(ProductionPendingBackend, 'inspect', different)
    result = kb.insert(kb.write('b.md', '# b'))
    assert result['status'] == 'failed' and 'differs from READY' in result['error']
    assert kb.pub.get_head('demo') == active


# --- files written just before their registration was interrupted ---------------------------

def test_drop_removes_files_whose_registration_was_interrupted(kb, monkeypatch):
    kb.insert(kb.write('a.md', '# a'))
    monkeypatch.setattr(PublicationRepositories, 'store_candidate', lambda *a, **k: (_ for _ in ()).throw(
        sqlite3.OperationalError('database is locked')), raising=True)
    failed = kb.insert(kb.write('b.md', '# b'))
    monkeypatch.undo()
    assert failed['status'] == 'failed' and failed['released'] is True
    kb.prep.store.put_source('demo', b'captured but never registered')
    with pytest.raises(RuntimeError):  # stopped between the identity claim and its payload
        kb.prep.store.put_derived('demo', 'asset-late', 'publication_manifest', b'{}',
                                  _fault=lambda step, path: step == 'after_claim' and _stop())
    assert kb.drop()['status'] == 'deleted'
    assert not (kb.prep.store.root / kb.prep.store._kb('demo')).exists()


def _stop():
    raise RuntimeError('stopped')


@pytest.mark.parametrize('case', ['stray', 'no_claim', 'changed', 'foreign_claim', 'renamed_source'])
def test_drop_still_refuses_files_it_cannot_attribute(kb, case):
    kb.insert(kb.write('a.md', '# a'))
    store = kb.prep.store
    ref = store.put_derived('demo', 'asset-late', 'publication_manifest', b'{}')
    path, claim, folder = store.root / ref.storage_ref, store._claim_path(ref), store.root / store._kb('demo')
    if case == 'stray':
        (folder / 'notes.txt').write_bytes(b'mine')
    elif case == 'no_claim':
        claim.unlink()
    elif case == 'changed':
        path.write_bytes(b'{"changed":1}')
    elif case == 'foreign_claim':
        claim.write_bytes(claim.read_bytes().replace(b'"demo"', b'"other"'))
    else:
        source = store.root / store.put_source('demo', b'late').storage_ref
        source.rename(source.with_name('0' * 64))
    with pytest.raises(DropError, match='Unknown file'):
        kb.drop()
    assert folder.is_dir() and kb.names() == ['a.md']
