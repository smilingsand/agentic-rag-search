"""Bind the Agent to the tools of one pinned published KB."""
from copy import copy

from .dispatcher import ToolDispatcher


PUBLISHED_TOOLS=frozenset({'search_documents','read_document','find_in_document'})

def published_dispatcher(query,*,max_result_chars=12000,document_limits=None):
    """Three real tools over one pinned QueryApplication; no legacy links/taxonomy."""
    read_tool, find_tool = query.read_tool, query.find_tool
    if document_limits is not None:
        read_tool, find_tool = copy(read_tool), copy(find_tool)
        read_tool.limits = find_tool.limits = document_limits
    return ToolDispatcher(dict(search_documents=query.search_tool,read_document=read_tool,
        find_in_document=find_tool),allowed_tools=PUBLISHED_TOOLS,bind_evidence=True,bounded_search=True,
        operation=query.repository.query_operation,debug=query.debug,max_result_chars=max_result_chars)
