from agentic_rag.agent.evidence_acquisition import AcquisitionGuidance
from agentic_rag.agent.budget_close import bounded_close
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.token_budget import _validate_links
from agentic_rag.llm.chat import Message
from test_budget_close import registered


def test_close_discards_only_ephemeral_guidance():
    _, _, ledger, request = registered()
    request = request.model_copy(update={'messages': request.messages + [
        AcquisitionGuidance(role='system', content='No registered evidence.'),
        Message(role='system', content='Security policy remains.')]})
    close, ids = bounded_close(request, ledger, {}, SafeData(), prompt_budget=5000, max_chars=10000)
    assert close and ids
    assert not any(isinstance(m, AcquisitionGuidance) for m in close.messages)
    assert any('Security policy remains.' in (m.content or '') for m in close.messages)
    assert any('verified_excerpts' in (m.content or '') for m in close.messages if m.role == 'tool')
    _validate_links(close.messages)
