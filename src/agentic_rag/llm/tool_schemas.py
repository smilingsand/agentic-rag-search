"""Lazy export of public A4 request models, without constructing any tools."""
from .chat import FunctionTool


def document_parameter_bounds(name, limits):
    """Project trusted A4 instance policy, without changing its request models."""
    if name == 'find_in_document':
        return dict(max_matches=dict(minimum=1, maximum=limits.max_matches_per_call),
                    context_lines=dict(minimum=0, maximum=limits.max_context_lines),
                    query=dict(maxLength=limits.max_query_characters))
    if name == 'read_document':
        return dict(max_lines=dict(minimum=1, maximum=limits.max_lines_per_call),
                    max_headings=dict(minimum=1, maximum=limits.max_headings_per_call))
    return {}


def a4_function_tools(*, find_limits=None, read_limits=None) -> list[FunctionTool]:
    from agentic_rag.retrieval.providers import SearchRequest
    from agentic_rag.tools.document_models import ReadRequest, FindRequest
    from agentic_rag.tools.link_models import FollowLinksRequest
    tools = [FunctionTool(name=name, description=description, parameters=model.model_json_schema())
        for name, description, model in [
            ('search_documents', 'Find candidate documents; search hits are not verified evidence.', SearchRequest),
            ('read_document', 'Read bounded text. overview is navigation ONLY, never Evidence Receipts; use heading_query to find titles, '
             'then Read(section/lines) for evidence. No match: try Find or sequential overview. '
             'heading_offset pages matches when filtered. lines accepts start_line/stop_line/max_lines; '
             'section requires section_id. full has no range arguments. Omit unused fields.', ReadRequest),
            ('find_in_document', 'Find a nonblank literal single-line phrase, not a regular expression. '
             'Use bounded max_matches/context_lines or omit them for A4 defaults. '
             'Zero matches do not establish absence from other documents.', FindRequest),
            ('follow_document_links', 'List recorded local document links; never fetch external URLs.', FollowLinksRequest),
        ]]
    # Optional projection keeps the original A5.1 export contract for existing callers.
    for tool in tools:
        limits = find_limits if tool.name == 'find_in_document' else read_limits if tool.name == 'read_document' else None
        if limits is None:
            continue
        for field, bounds in document_parameter_bounds(tool.name, limits).items():
            prop = tool.parameters['properties'][field]
            branches = prop.get('anyOf', [prop])
            for branch in branches:
                if branch.get('type') != 'null':
                    branch.update(bounds)
        if tool.name == 'read_document':
            # A4 model_validator remains authoritative (including reversed intervals).
            branches = []
            for mode in ('overview', 'lines', 'full', 'section'):
                properties = dict(mode=dict(const=mode))
                forbidden = []
                if mode != 'lines': forbidden += ['start_line', 'stop_line', 'max_lines']
                if mode != 'overview': forbidden += ['heading_offset', 'max_headings', 'heading_query']
                if mode != 'section': forbidden += ['section_id']
                properties.update({f:dict(type='null') for f in forbidden})
                branch = dict(properties=properties)
                if mode != 'lines': branch['required'] = ['mode']
                if mode == 'section':
                    properties['section_id'] = dict(type='string', minLength=1)
                    branch['required'].append('section_id')
                branches.append(branch)
            tool.parameters['anyOf'] = branches
    return tools


def published_tool_schema(tool):
    """Smaller model input schema; server request validators remain authoritative.

    Models select document IDs in the pinned repository. Full reference objects
    are server-owned and still accepted/validated by the underlying tools.
    """
    from copy import deepcopy
    schema = deepcopy(tool.parameters)
    schema.get('properties', {}).pop('expected_reference', None)
    if tool.name == 'read_document':
        # A hash alone requires expected_reference for published reads. The
        # model uses document ID/range; the repository supplies the pinned pair.
        schema.get('properties', {}).pop('expected_sha256', None)
    # Published Find continuation needs its full server-issued reference. Keep
    # FindCursor unchanged: load_content rejects hash-only published cursors.
    # Keep only definitions reachable from the projected public arguments.
    _prune_definitions(schema)
    description = tool.description
    if tool.name == 'read_document':
        description += ' Full may return partial lines; overview is navigation.'
    return tool.model_copy(update={'parameters': schema, 'description': description})


def _prune_definitions(schema):
    definitions = schema.pop('$defs', {})
    needed = set()
    def visit(value):
        if isinstance(value, dict):
            ref = value.get('$ref', '')
            if ref.startswith('#/$defs/'):
                name = ref[len('#/$defs/'):]
                if name not in needed:
                    needed.add(name)
                    visit(definitions[name])
            for key, child in value.items():
                if key != '$ref': visit(child)
        elif isinstance(value, list):
            for child in value: visit(child)
    visit(schema)
    if needed:
        schema['$defs'] = {key: value for key, value in definitions.items() if key in needed}


def acquisition_tool_schemas(tools,*,find_cursor_available):
    """Initial Find needs no continuation argument; backend remains unchanged.

    Restore the complete schema as soon as a native result offers a cursor.
    All three tools and ordinary Find arguments remain available throughout.
    """
    if find_cursor_available:return tools
    from copy import deepcopy
    projected=[]
    for tool in tools:
        if tool.name!='find_in_document':projected.append(tool);continue
        schema=deepcopy(tool.parameters)
        schema.get('properties',{}).pop('cursor',None)
        _prune_definitions(schema)
        projected.append(tool.model_copy(update=dict(parameters=schema,
            description=tool.description+' Continuation cursor is offered after Find returns a next_cursor.')))
    return projected
