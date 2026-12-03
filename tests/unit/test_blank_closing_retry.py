import json
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.llm.chat import ChatTokenUsage
from agentic_rag.output_adapter.research_lite import ABSTENTIONS
from test_lite_final_repair import settings
from test_read_failure_diagnostics import observed_query


def test_blank_finalization_can_use_independent_repair_quota():
    class Model:
        def __init__(self): self.requests=[]
        def complete(self, request):
            self.requests.append(request)
            n=len(self.requests)
            if n==1:
                response=mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r'))
            elif n==2:
                assert request.tool_choice=='none'
                response=mock_response(content='   ')
            else:
                assert n==3 and request.tool_choice=='none'
                ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
                assert len(ids)==1
                response=mock_response(content=json.dumps({'answers':[{'text':ABSTENTIONS[1],'evidence_ids':[]}]}))
            return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=280,completion_tokens=20,total_tokens=300)})
    model=Model()
    result=DocumentAgent(model,published_dispatcher(observed_query()),settings().model_copy(update={'max_llm_rounds':1,'allow_finalization':True}),research_protocol='semantic-lite-v1').run('Explain guide')
    assert result.stop_reason=='FINAL_ANSWER' and len(model.requests)==3
    assert result.finalization_requests==2


