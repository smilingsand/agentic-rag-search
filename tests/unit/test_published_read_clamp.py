import json
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call
from test_published_ledger_boundary import make_ledger
from test_m6_a_research import world
from test_read_presentation import setup_query, delivered

@pytest.mark.parametrize('start', [1, 40])
def test_clipped_range_and_receipt(monkeypatch, start):
    text=''.join(f'line {i}\n' for i in range(1,44))
    _,dispatcher,ledger=setup_query(monkeypatch,text)
    result,payload=delivered(dispatcher,ledger,dict(document_id='generic-id',start_line=start,stop_line=100),'read')
    assert result.status=='success'
    data=payload['data']
    assert data['text']==''.join(text.splitlines(keepends=True)[start-1:])
    assert data['requested_range']==dict(start_line=start,stop_line=100)
    assert (data['start_line'],data['end_line'])==(start,43)
    assert data['end_of_document_clipped'] and not data['has_more'] and data['continuation'] is None
    assert len(ledger.items)==len(payload['evidence_receipts'])==1
    position=next(iter(ledger.items.values())).reference.position
    assert (position.start_line,position.end_line)==(start,43)
    ledger.validate_all()

def test_bounded_pages_stop_at_end(monkeypatch):
    text=('abcde '*40+'\n')*43
    _,dispatcher,ledger=setup_query(monkeypatch,text,limit=2000)
    args=dict(document_id='generic-id',start_line=1,stop_line=100,max_lines=10)
    pages=[]
    for n in range(43):
        result,payload=delivered(dispatcher,ledger,args,f'page{n}')
        assert result.status=='success'
        data=payload['data'];pages.append(data['text'])
        if not data['has_more']:
            assert data['end_line']==43 and data['continuation'] is None
            break
        assert data['continuation']['stop_line']==43
        args=data['continuation']
    else:pytest.fail('Unexpected phantom continuation')
    assert ''.join(pages)==text
    result,_=delivered(dispatcher,ledger,dict(document_id='generic-id',max_lines=101),'limit')
    assert result.status!='success'

@pytest.mark.parametrize('content,args',[
    ('line\n'*43,dict(start_line=44,stop_line=100)),
    ('line\n'*43,dict(start_line=40,stop_line=30)),
    ('',dict(start_line=1,stop_line=100)),
])
def test_invalid_ranges_fail(monkeypatch,content,args):
    _,dispatcher,ledger=setup_query(monkeypatch,content)
    result,_=delivered(dispatcher,ledger,dict(document_id='generic-id',**args),'bad')
    assert result.status!='success' and not ledger.items

def test_no_stop_with_max_lines(monkeypatch):
    _,dispatcher,ledger=setup_query(monkeypatch,'line\n'*3)
    result,payload=delivered(dispatcher,ledger,dict(document_id='generic-id',max_lines=2),'read')
    assert result.status=='success' and payload['data']['end_line']==2
    assert payload['data']['continuation']['stop_line']==3
    assert not payload['data']['end_of_document_clipped']

def test_real_published_path_registers_without_extra_asset_reads(world,monkeypatch):
    dispatcher=published_dispatcher(world.c2.app);ledger=make_ledger(dispatcher)
    reads=[];original=world.store._read_file
    monkeypatch.setattr(world.store,'_read_file',lambda *a,**k:(reads.append(1),original(*a,**k))[1])
    call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=100),'clamped')
    result=dispatcher.dispatch(call)
    assert result.status=='success'
    reads.clear()
    decorated=ledger.decorate(call,result,max_payload_chars=12000)
    payload=json.loads(decorated.payload_json);data=payload['data']
    assert data['text']=='# Guide\nneedle one\nneedle two\n'
    assert data['requested_range']==dict(start_line=1,stop_line=100)
    assert data['end_line']==3 and data['end_of_document_clipped'] and not data['has_more']
    assert len(payload['evidence_receipts'])==len(ledger.items)==1
    assert next(iter(ledger.items.values())).reference.position.end_line==3
    ledger.validate_all()
    assert not reads

def test_clamped_read_rejects_changed_identity_and_revoked_session(monkeypatch):
    query,dispatcher,ledger=setup_query(monkeypatch,'line\n'*3)
    forged=query.repository.ref.model_copy(update={'source_sha256':'b'*64})
    args=dict(document_id='generic-id',start_line=1,stop_line=100,expected_reference=forged.model_dump(mode='json'))
    result,_=delivered(dispatcher,ledger,args,'foreign')
    assert result.status!='success' and not ledger.items
    query.repository.active=False
    result,_=delivered(dispatcher,ledger,dict(document_id='generic-id',start_line=1,stop_line=100),'revoked')
    assert result.status!='success' and not ledger.items

def test_clamped_read_rejects_corrupt_source(world):
    dispatcher=published_dispatcher(world.c2.app);ledger=make_ledger(dispatcher)
    ref=world.c2.manifest.entries[0].version.source_asset
    path=world.store.root.joinpath(*ref.storage_ref.split('/'))
    original=path.read_bytes()
    try:
        path.write_bytes(original+b'corrupt')
        result=dispatcher.dispatch(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=100),'corrupt'))
        assert result.status!='success' and not ledger.items
    finally:
        path.write_bytes(original)

def test_published_agent_receives_clipped_read_and_receipt(world):
    from test_m6_a_research import Planner
    from tests.support.agent import mock_response
    from agentic_rag.research import PublishedResearch
    class ClippedPlanner(Planner):
        def complete(self,request):
            response=super().complete(request)
            if response.tool_calls and response.tool_calls[0].name=='read_document':
                return mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=100),'r'))
            return response
    model=ClippedPlanner(direct=True)
    answer=PublishedResearch(world.c2.app,provider_factory=lambda:model).answer('Explain the guide')
    assert answer['status']=='completed',answer
    results=[json.loads(m.content) for req in model.requests for m in req.messages if m.role=='tool']
    reads=[p for p in results if p.get('data',{}).get('result_kind')=='read_page']
    assert reads and reads[0]['data']['end_line']==3 and reads[0]['data']['end_of_document_clipped']
    assert len(reads[0]['evidence_receipts'])==1
