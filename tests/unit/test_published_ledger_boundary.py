"""Offline published evidence boundary and reproducible stage measurements."""
import json
from time import perf_counter
import pytest

from test_m6_a_research import world
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call
from agentic_rag.agent.evidence_ledger import EvidenceLedger
from agentic_rag.agent.evidence_models import EvidenceError
from agentic_rag.agent.models import EvidenceSettings
from agentic_rag.agent.safety import SafeData
from agentic_rag.query import QueryApplication


def make_ledger(dispatcher):
    return EvidenceLedger(dispatcher._tools, EvidenceSettings(), run_id='offline',
                          safe=SafeData(), record=lambda event: None,
                          delivery_validator=dispatcher.validate_delivery)


def test_delivery_optimization_and_benchmark(world, monkeypatch):
    counts = [0]
    original = world.store._read_file
    def counted(*args, **kwargs):
        counts[0] += 1
        return original(*args, **kwargs)
    monkeypatch.setattr(world.store, '_read_file', counted)
    for name, args in [('read_document', dict(document_id='generic-id', start_line=1, stop_line=3)),
                       ('find_in_document', dict(document_id='generic-id', query='needle', max_matches=2, context_lines=0))]:
        stats=[]
        for optimized in (False, True):
            dispatcher=published_dispatcher(world.c2.app)
            ledger=make_ledger(dispatcher)
            if not optimized:
                monkeypatch.setattr(ledger, '_trusted_dispatch', lambda tool: False)
            call=mock_call(name,args,'bench')
            counts[0]=0; start=perf_counter(); result=dispatcher.dispatch(call)
            dispatch_ms=(perf_counter()-start)*1000; dispatch_reads=counts[0]
            assert result.status=='success'
            counts[0]=0; start=perf_counter(); ledger.decorate(call,result,max_payload_chars=12000)
            registration_ms=(perf_counter()-start)*1000; registration_reads=counts[0]
            assert ledger.items
            counts[0]=0; start=perf_counter(); ledger.validate_all()
            final_ms=(perf_counter()-start)*1000; final_reads=counts[0]
            stats.append((dispatch_reads,registration_reads,final_reads))
            print(f'{name} optimized={optimized} dispatch={dispatch_ms:.2f}ms/{dispatch_reads} reads '
                  f'register={registration_ms:.2f}ms/{registration_reads} reads final={final_ms:.2f}ms/{final_reads} reads')
        assert stats[1][1:] == (0,0)
        assert stats[0][1] > 0 and stats[0][2] > 0


def test_delivery_replay_mutation_and_revoked_lease(world):
    query=QueryApplication.open(world.c2.sessions,kb_id='c')
    dispatcher=published_dispatcher(query); ledger=make_ledger(dispatcher)
    call=mock_call('find_in_document',dict(document_id='generic-id',query='needle',max_matches=2),'f')
    result=dispatcher.dispatch(call)
    assert result.status=='success'
    ledger.decorate(call,result,max_payload_chars=12000)
    assert len(ledger.items)>=1
    with pytest.raises(EvidenceError):ledger.decorate(call,result,max_payload_chars=12000)
    ledger.validate_all()
    query.close()
    with pytest.raises(EvidenceError):ledger.validate_all()


def test_forged_result_fails_before_registration(world):
    dispatcher=published_dispatcher(world.c2.app); ledger=make_ledger(dispatcher)
    call=mock_call('find_in_document',dict(document_id='generic-id',query='needle'),'f')
    result=dispatcher.dispatch(call); payload=json.loads(result.payload_json)
    payload['data']['matches'][0]['start_column']=999
    with pytest.raises(EvidenceError):
        ledger.decorate(call,result.model_copy(update={'payload_json':json.dumps(payload)}),max_payload_chars=12000)
    assert not ledger.items


def test_changed_asset_after_execution_fails_next_access(world):
    dispatcher=published_dispatcher(world.c2.app); ledger=make_ledger(dispatcher)
    call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'before')
    result=dispatcher.dispatch(call)
    assert result.status=='success'
    ref=world.c2.manifest.entries[0].version.source_asset
    path=world.store.root.joinpath(*ref.storage_ref.split('/'))
    original=path.read_bytes()
    try:
        path.write_bytes(original+b'changed')
        ledger.decorate(call,result,max_payload_chars=12000)
        ledger.validate_all()
        later=dispatcher.dispatch(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'after'))
        assert later.status!='success'
    finally:
        path.write_bytes(original)
