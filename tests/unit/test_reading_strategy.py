"""Prompt contracts and scripted native evidence flow; no stochastic-model claim."""
import json
from math import ceil
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.models import AgentSettings,EvidenceSettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.agent.lite_runtime import LITE_SYSTEM_PROMPT
from agentic_rag.agent.token_budget import prompt_envelope,prompt_anchor_for
from agentic_rag.llm.chat import ChatTokenUsage
from agentic_rag.llm.tool_schemas import a4_function_tools,published_tool_schema
from test_read_failure_diagnostics import observed_query
from test_registration_diagnostics import offline
from test_m6_user_presentation import MemoryRepository

class GuidedReader:
    def __init__(self,navigate=False,find=False):
        self.navigate=navigate;self.find=find;self.requests=[];self.anchor=None;self.used=0
    def complete(self,request):
        try:return self._complete(request)
        except Exception as exc:
            self.failure=repr(exc);raise
    def _complete(self,request):
        self.requests.append(request)
        prompt='\n'.join(m.content or '' for m in request.messages if m.role=='system')
        assert 'Search and headings are navigation' in prompt and 'claims require valid Read/Find receipts' in prompt and 'Short query: prefer bounded Read(lines)' in prompt
        if request.tools:
            read=next(t for t in request.tools if t.name=='read_document')
            assert 'never Evidence Receipts' in read.description
            assert read.parameters['properties']['mode']['default']=='lines'
        else:
            assert request.tool_choice=='none'
        reserve=prompt_envelope(request,self.anchor,allow_rewrite=True,allow_close=not request.tools)
        assert self.used+reserve+request.max_output_tokens<=16000
        results=[json.loads(m.content) for m in request.messages if m.role=='tool']
        ids=[r['evidence_id'] for data in results for r in data.get('evidence_receipts',[])]
        if ids:
            response=mock_response(content=json.dumps(dict(answers=[dict(text='The source contains a needle example.',evidence_ids=ids)])))
        elif not results:
            response=mock_response(mock_call('search_documents',dict(query='guide',top_k=1),'search'))
        else:
            candidates=results[0]['data']['results'];doc=candidates[0]['document_id']
            overviews=[r for r in results if r.get('data',{}).get('mode')=='overview']
            if self.navigate and not overviews:
                response=mock_response(mock_call('read_document',dict(document_id=doc,mode='overview',max_headings=2),'overview'))
            elif self.find:
                response=mock_response(mock_call('find_in_document',dict(document_id=doc,query='needle',max_matches=1),'find'))
            else:
                # A repeated overview is not selected once a location is known.
                start=overviews[-1]['data']['headings'][-1]['start_line'] if overviews else 1
                response=mock_response(mock_call('read_document',dict(document_id=doc,mode='lines',start_line=start,max_lines=3),'body'))
        wire=json.dumps(dict(messages=[m.wire() for m in request.messages],tools=[t.wire() for t in request.tools]),ensure_ascii=False)
        pt=ceil(len(wire.encode())/4);ct=ceil(len(response.model_dump_json().encode())/4)
        assert pt<=reserve and ct<=request.max_output_tokens
        self.anchor=prompt_anchor_for(request,pt);self.used+=pt+ct
        return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=pt,completion_tokens=ct,total_tokens=pt+ct)})

@pytest.mark.parametrize('navigate,find,long_doc',[(False,False,False),(True,False,False),(True,False,True),(True,True,False)])
def test_scripted_navigation_transitions_to_registered_text(navigate,find,long_doc,monkeypatch):
    if long_doc:monkeypatch.setattr(MemoryRepository,'text','# Guide\nintro\n# Details\nneedle fact\n'+('background\n'*150))
    q=observed_query();original=q.repository.get_markdown
    q.repository.get_markdown=lambda doc:original(doc).model_copy(update={'line_count':len(q.repository.text.splitlines())})
    model=GuidedReader(navigate,find)
    result=DocumentAgent(model,published_dispatcher(q),AgentSettings(max_tool_calls=8,max_total_tokens=16000,
        evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('Explain guide')
    assert result.evidence_report['ledger']['item_count']>0,(result.stop_reason,getattr(model,'failure',None),len(model.requests),[e.get('read_mode') for e in q.debug._trace.events if e.get('phase')=='agent_pipeline'])
    assert result.status=='completed' and result.answer, (result.stop_reason,getattr(model,'failure',None))
    assert result.known_total_tokens==model.used<=16000
    events=[e for e in q.debug._trace.events if e.get('phase')=='agent_pipeline']
    overview=[e for e in events if e.get('read_mode')=='overview']
    assert len(overview)==int(navigate)
    if overview:assert overview[0]['receipt_count']==0 and overview[0]['registration_skip_reason']=='READ_OVERVIEW'
    assert events[-1]['receipt_count']>0 and events[-1]['evidence_registration_probes_delta']>0
    assert len(events)==2+int(navigate)<=8
    assert events[-1]['find_match_count']>0 if find else events[-1]['read_text_chars']>0
    assert len(model.requests)==3+int(navigate)

@pytest.mark.parametrize('mode,empty',[('overview',False),('lines',True)])
def test_navigation_or_empty_text_cannot_support_forged_answer(mode,empty,monkeypatch):
    if empty:monkeypatch.setattr(MemoryRepository,'text','')
    q=observed_query()
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if self.calls==1:return mock_response(mock_call('read_document',dict(document_id='generic-id',mode=mode),'read'))
            assert not any(json.loads(m.content).get('evidence_receipts') for m in request.messages if m.role=='tool')
            return mock_response(content=json.dumps(dict(answers=[dict(text='Unsupported fact',evidence_ids=['ev_forged'])])))
    result=DocumentAgent(Model(),published_dispatcher(q),AgentSettings(evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('Explain guide')
    assert result.status!='completed' and result.answer is None and result.evidence_report['ledger']['item_count']==0


def test_strategy_text_and_schema_remain_small_and_default_lines():
    q=observed_query();tools=published_dispatcher(q).schemas
    read=next(t for t in tools if t.name=='read_document')
    assert read.parameters['properties']['mode']['default']=='lines'
    assert 'overview is navigation ONLY' in read.description
    assert 'paginate when needed' in LITE_SYSTEM_PROMPT
    serialized=json.dumps([t.wire() for t in tools],ensure_ascii=False,separators=(',',':'))
    assert len(LITE_SYSTEM_PROMPT)+len(serialized)<9000
