"""Exact-size Read projection and receipt provenance, synthetic memory only."""
import json
import pytest
import httpx
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call
from agentic_rag.agent.evidence_ledger import EvidenceLedger
from agentic_rag.agent.evidence_models import EvidenceError
from agentic_rag.agent.models import EvidenceSettings
from agentic_rag.agent.safety import SafeData
from agentic_rag.tools.document_models import DocumentToolLimits
from test_m6_user_presentation import FixtureQuery,MemoryRepository

@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a,**k):raise AssertionError('No real HTTP or model')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',deny)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',deny)


def setup_query(monkeypatch,text,limit=12000,huge=False):
    monkeypatch.setattr(MemoryRepository,'text',text)
    q=FixtureQuery()
    original_markdown=q.repository.get_markdown
    q.repository.get_markdown=lambda doc:original_markdown(doc).model_copy(update={'line_count':len(text.splitlines())})
    if huge:q.repository.ref=q.repository.ref.model_copy(update={'title':'T'*20000,'source_path':'PRIVATE_SOURCE'*3000,'markdown_path':'PRIVATE_ASSET'*3000})
    d=published_dispatcher(q,max_result_chars=limit)
    ledger=EvidenceLedger(d._tools,EvidenceSettings(enabled=True),run_id='synthetic',safe=SafeData(),record=lambda e:None,delivery_validator=d.validate_delivery,compact_receipts=True)
    return q,d,ledger


def delivered(d,ledger,args,call_id):
    call=mock_call('read_document',args,call_id);raw=d.dispatch(call)
    if raw.status!='success':return raw,None
    decorated=ledger.decorate(call,raw,max_payload_chars=d.max_result_chars)
    return decorated,json.loads(decorated.payload_json)


def test_small_read_keeps_text_position_identity_and_verified_receipt(monkeypatch):
    text='# Guide\nneedle one\nneedle two\n';q,d,ledger=setup_query(monkeypatch,text)
    basic=q.read_tool.execute(dict(document_id='generic-id',start_line=2,stop_line=3))
    result,payload=delivered(d,ledger,dict(document_id='generic-id',start_line=2,stop_line=3),'r')
    data=payload['data']
    assert data['text']==basic.text and (data['start_line'],data['end_line'])==(2,3)
    assert not data['has_more'] and data['continuation'] is None
    assert data['scope']['publication_id']=='p1' and payload['evidence_receipts']
    assert len(result.payload_json)<=12000
    item=next(iter(ledger.items.values()))
    assert item.reference.document_reference==q.repository.ref
    ledger.validate_all()


@pytest.mark.parametrize('unicode_escaped',[False,True])
def test_many_lines_exact_size_nonoverlap_complete_coverage(monkeypatch,unicode_escaped):
    line=('中文\\\"\t😀'*12 if unicode_escaped else 'synthetic '*15)+'\n'
    text=line*125;q,d,ledger=setup_query(monkeypatch,text,limit=2000)
    args=dict(document_id='generic-id',start_line=1,stop_line=125)
    chunks=[];positions=[]
    for page in range(150):
        result,payload=delivered(d,ledger,args,'page'+str(page))
        assert result.status=='success',result.error_code
        assert len(result.payload_json)<=2000
        data=payload['data'];chunks.append(data['text']);positions.append((data['start_line'],data['end_line']))
        receipt=payload['evidence_receipts'][0]
        assert (receipt['start_line'],receipt['end_line'])==positions[-1]
        item=ledger.items[receipt['evidence_id']]
        assert item.reference.excerpt=='\n'.join(data['text'].splitlines())
        assert (item.reference.position.start_line,item.reference.position.end_line)==positions[-1]
        if not data['has_more']:break
        assert data['truncated'] and data['next_start_line']==data['end_line']+1
        args=data['continuation']
    else:pytest.fail('Paging did not terminate')
    assert ''.join(chunks)==text and positions[0][0]==1 and positions[-1][1]==125
    assert all(a[1]+1==b[0] for a,b in zip(positions,positions[1:]))
    assert all(item.reference.position.end_line<=positions[-1][1] for item in ledger.items.values())


def test_huge_nested_metadata_stays_backend_and_receipts_fit(monkeypatch):
    q,d,ledger=setup_query(monkeypatch,'# Guide\nneedle one\n',huge=True)
    args=dict(document_id='generic-id',start_line=1,stop_line=2)
    baseline=len(d.safe.json(dict(ok=True,data=q.read_tool.execute(args).model_dump(mode='json'))))
    result,payload=delivered(d,ledger,args,'huge')
    assert baseline>12000 and result.status=='success' and len(result.payload_json)<=12000
    assert 'PRIVATE_SOURCE' not in result.payload_json and 'PRIVATE_ASSET' not in result.payload_json
    assert next(iter(ledger.items.values())).reference.document_reference==q.repository.ref
    assert payload['data']['text']=='# Guide\nneedle one\n'


@pytest.mark.parametrize('case',['long_line','tiny','full'])
def test_impossible_pages_fail_closed_without_evidence(monkeypatch,case):
    text='x'*13000+'\n' if case=='long_line' else ('x'*500+'\n')*6
    q,d,ledger=setup_query(monkeypatch,text,limit=1024)
    args=dict(document_id='generic-id',mode='full' if case=='full' else 'lines')
    result,payload=delivered(d,ledger,args,'impossible')
    assert result.status!='success' and result.error_code=='READ_OUTPUT_LIMIT_EXCEEDED'
    assert len(result.payload_json)<=1024 and not ledger.items and payload is None


def test_end_range_and_custom_line_limit_continuation(monkeypatch):
    q,d,ledger=setup_query(monkeypatch,'needle\n'*20)
    q.read_tool.limits=DocumentToolLimits(max_lines_per_call=2)
    result,payload=delivered(d,ledger,dict(document_id='generic-id',start_line=3,stop_line=7),'range')
    assert (payload['data']['start_line'],payload['data']['end_line'])==(3,4)
    assert payload['data']['continuation']['max_lines']==2
    assert payload['data']['continuation']['stop_line']==7
    result,payload=delivered(d,ledger,payload['data']['continuation'],'next')
    assert (payload['data']['start_line'],payload['data']['end_line'])==(5,6)


def test_delivery_tampering_and_stale_or_cross_publication_fail(monkeypatch):
    q,d,ledger=setup_query(monkeypatch,'# Guide\nneedle\n',limit=2000)
    call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=2),'read')
    raw=d.dispatch(call);payload=json.loads(raw.payload_json);payload['data']['text']='forged'
    with pytest.raises(EvidenceError):ledger.decorate(call,raw.model_copy(update={'payload_json':json.dumps(payload)}),max_payload_chars=2000)
    assert not ledger.items
    forged=q.repository.ref.model_copy(update={'source_sha256':'b'*64})
    assert d.dispatch(mock_call('read_document',dict(document_id='generic-id',expected_reference=forged.model_dump(mode='json')),'cross')).status!='success'
    q.repository.active=False
    assert d.dispatch(mock_call('read_document',dict(document_id='generic-id'),'stale')).status!='success'


def test_read_find_share_full_backend_reference(monkeypatch):
    q,d,ledger=setup_query(monkeypatch,'# Guide\nneedle one\nneedle two\n')
    _,read=delivered(d,ledger,dict(document_id='generic-id',start_line=2,stop_line=2),'read')
    call=mock_call('find_in_document',dict(document_id='generic-id',query='needle',max_matches=1),'find')
    found=ledger.decorate(call,d.dispatch(call),max_payload_chars=12000)
    assert found.status=='success' and json.loads(found.payload_json)['evidence_receipts']
    assert read['data']['document_id']=='generic-id'
    ledger.validate_all()
