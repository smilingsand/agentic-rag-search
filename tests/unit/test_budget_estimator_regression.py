import json
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.models import AgentSettings, EvidenceSettings, RetrievalStrategySettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.agent.token_budget import prompt_anchor_for, prompt_components
from agentic_rag.llm.chat import ChatRequest, ChatTokenUsage, Message
from test_m6_user_presentation import FixtureQuery
from test_budget_close import registered, SAFE
from agentic_rag.agent.budget_close import bounded_close


def test_observed_overlap_reserves_new_unicode_as_bytes_and_guards_controls():
    old = ChatRequest(messages=[Message(role='system', content='p' * 6000), Message(role='user', content='q' * 1000), Message(role='assistant', content='old' * 1000)])
    anchor = prompt_anchor_for(old, 3000)
    rewritten = old.model_copy(update={'messages': old.messages[:2] + [Message(role='user', content='中文😀' * 20)]})
    parts = prompt_components(rewritten, anchor, allow_rewrite=True)
    assert parts['estimator_mode'] == 'observed_overlap'
    assert parts['upper_uncertainty'] >= 256
    assert parts['prompt_token_reserve'] < prompt_components(rewritten)['prompt_token_reserve']
    changed = rewritten.model_copy(update={'temperature': 0.5})
    assert prompt_components(changed, anchor, allow_rewrite=True)['estimator_mode'] == 'wire_bound'
    short = ChatRequest(messages=[Message(role='user', content='x')])
    assert prompt_components(short, prompt_anchor_for(short, 1), allow_rewrite=True)['estimator_mode'] == 'prefix_bound'


def test_close_reports_budget_and_character_rejection_independently():
    _, _, ledger, request = registered()
    stats = {}
    assert bounded_close(request, ledger, {}, SAFE, prompt_budget=1, max_chars=10000, stats=stats)[0] is None
    assert stats['closing_candidate_count'] and stats['closing_budget_rejections'] and not stats['closing_char_rejections']
    stats = {}
    assert bounded_close(request, ledger, {}, SAFE, prompt_budget=10000, max_chars=1, stats=stats)[0] is None
    assert stats['closing_char_rejections'] and not stats['closing_budget_rejections']


@pytest.mark.parametrize("exceeds", [False, True])
def test_three_observed_calls_can_finish_with_verified_evidence_offline(exceeds):
    class Model:
        calls = 0
        def complete(self, request):
            self.calls += 1
            if self.calls <= 3:
                calls = [mock_call('search_documents', {'query':'needle'}, 's1'),
                         mock_call('read_document', {'document_id':'generic-id', 'mode':'overview'}, 'r1'),
                         mock_call('read_document', {'document_id':'generic-id', 'start_line':1, 'stop_line':3}, 'r2')]
                usages = [(1900, 100), (4103, 100), (4589, 107)]
                p, c = usages[self.calls-1]
                return mock_response(calls[self.calls-1]).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=p,completion_tokens=c,total_tokens=p+c)})
            ids = []
            for message in request.messages:
                if message.role == 'tool':
                    ids += [r['evidence_id'] for r in json.loads(message.content).get('evidence_receipts', [])]
                elif message.role == 'user' and message.content.startswith('{'):
                    ids += [r['evidence_id'] for r in json.loads(message.content).get('verified_excerpts', [])]
            assert ids
            p, c = (6000 if exceeds else 1000), 100
            return mock_response(content=json.dumps({'answers':[{'text':'The guide has examples.', 'evidence_ids':list(dict.fromkeys(ids))}]})).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=p,completion_tokens=c,total_tokens=p+c)})
    model=Model()
    result=DocumentAgent(model,published_dispatcher(FixtureQuery()),AgentSettings(max_total_tokens=16000,max_llm_rounds=5,evidence=EvidenceSettings(enabled=True),retrieval_strategy=RetrievalStrategySettings(query_guidance_enabled=False)),research_protocol='semantic-lite-v1').run('Explain guide')
    assert model.calls==4
    if exceeds:
        assert result.stop_reason=='PROMPT_ESTIMATE_EXCEEDED' and result.answer is None
    else:
        assert result.status=='completed', (result.stop_reason,result.retrieval_statistics)
        assert result.known_total_tokens==11999
