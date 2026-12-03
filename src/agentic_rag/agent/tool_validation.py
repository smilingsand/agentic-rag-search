"""Safe, actionable diagnostics derived from A4 validation and active limits."""
import math
from agentic_rag.llm.tool_schemas import document_parameter_bounds


def policy_issues(name, request, limits):
    issues = []
    for field, bounds in document_parameter_bounds(name, limits).items():
        value = getattr(request, field)
        if value is None:
            continue
        for constraint, cap in bounds.items():
            actual = len(value) if constraint == 'maxLength' else value
            if constraint in {'maximum', 'maxLength'} and actual > cap:
                issue = dict(field=field, **{constraint:cap},
                             hint=(f'Shorten {field} to the stated character limit.' if constraint=='maxLength'
                                   else f'Use {field} within the stated limit or omit this optional field.'))
                if isinstance(value, int): issue['received'] = value
                else: issue['received_chars'] = len(value)
                issues.append(issue)
    return issues


def model_issues(name, parsed, error):
    """Never echo Pydantic input, exception messages, query, IDs, paths or context."""
    issues = []
    for item in error.errors(include_input=False, include_url=False):
        loc = item['loc']
        if loc:
            field = str(loc[0])
            # Unknown field names are untrusted too; do not reflect them.
            from .dispatcher import REQUEST_MODELS
            if field not in REQUEST_MODELS[name].model_fields: field = 'arguments'
            issue = dict(field=field, type=item['type'], hint='Correct this field using the public Tool Schema.')
            value = parsed.get(field)
            if (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and (isinstance(value, int) or math.isfinite(value))): issue['received'] = value
            for key, target in [('ge','minimum'), ('le','maximum'), ('max_length','maxLength')]:
                cap = item.get('ctx', {}).get(key)
                if isinstance(cap, (int,float)): issue[target] = cap
            issues.append(issue)
    if not issues and name == 'read_document':
        mode = parsed.get('mode', 'lines')
        groups = [('lines', ('start_line','stop_line','max_lines')),
                  ('overview', ('heading_offset','max_headings','heading_query'))]
        for required_mode, fields in groups:
            for field in fields:
                if mode != required_mode and parsed.get(field) is not None:
                    issues.append(dict(field=field, required_mode=required_mode,
                        hint=f'{field} requires mode={required_mode}; omit it in other modes.'))
                    if mode in {'lines','section','overview','full'}: issues[-1]['received_mode']=mode
                    if isinstance(parsed[field],int): issues[-1]['received']=parsed[field]
        if mode == 'section' and parsed.get('section_id') is None:
            issues.append(dict(field='section_id', hint='section mode requires section_id from overview. Use lines mode for line ranges.'))
        elif mode != 'section' and parsed.get('section_id') is not None:
            issues.append(dict(field='section_id', hint='section_id is only allowed in section mode.'))
        start, stop = parsed.get('start_line', 1), parsed.get('stop_line')
        if isinstance(start, int) and isinstance(stop, int) and stop < start:
            issues.append(dict(field='stop_line', received=stop, minimum=start,
                               hint='stop_line must be at least start_line.'))
    return issues or [dict(field='arguments', hint='Use valid public Tool Schema arguments.')]
