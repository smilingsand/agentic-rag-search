"""Offline regression for run-local search reuse and request identities."""
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call
from agentic_rag.agent.models import RetrievalStrategySettings
from agentic_rag.agent.safety import SafeData
from test_q4_synthetic_continuation import Query


def test_search_cache_revalidates_and_preserves_call_associations():
    q=Query(); events=[]; count=[0]; original=q.search_tool.execute
    def execute(request):
        count[0]+=1
        return original(request)
    q.search_tool.execute=execute
    dispatcher=published_dispatcher(q)
    session=dispatcher.for_run(RetrievalStrategySettings(enabled=True),question='q',record=events.append,safe=SafeData(()))
    def search(id, **args):
        return session.dispatch(mock_call('search_documents',args,id))
    a=search('one',query='Day2 Day3',top_k=4)
    b=search('two',query='Day2 Day3',top_k=4)
    assert a.status==b.status=='success' and a.executed and b.reused and not b.executed
    assert b.call_id=='two' and b.reused_from_call_id=='one' and a.payload_json==b.payload_json
    assert count[0]==1
    search('three',query='Day2 Day4',top_k=4)
    search('four',query='Day2 Day3',top_k=3)
    search('five',query='Day2 Day3',top_k=4,strategy='bm25')
    assert count[0]==4
    q.repository._scope.publication_id='p2'
    search('six',query='Day2 Day3',top_k=4)
    assert count[0]==5
    assert any(e.get('decision')=='cache_hit' for e in events)


def test_failed_search_is_not_cached():
    q=Query(); original=q.search_tool.execute; calls=[0]
    def execute(request):
        calls[0]+=1
        if calls[0]==1: raise ValueError('synthetic failure')
        return original(request)
    q.search_tool.execute=execute
    session=published_dispatcher(q).for_run(RetrievalStrategySettings(enabled=True),question='q',record=lambda e:None,safe=SafeData(()))
    args=dict(query='Day2 Day3',top_k=4)
    assert session.dispatch(mock_call('search_documents',args,'a')).status!='success'
    assert session.dispatch(mock_call('search_documents',args,'b')).executed
    assert calls[0]==2
