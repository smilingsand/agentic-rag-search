"""Context size diagnostics without storing source text or a tokenizer."""
import json
from collections import Counter
from .safety import fingerprint


def context_statistics(messages, max_tool_result_chars):
    roles = Counter(m.role for m in messages)
    names, per_name, hashes, docs = {}, Counter(), [], []
    lengths = []
    for message in messages:
        for call in message.tool_calls:
            names[call.id] = call.name
        if message.role != 'tool':
            continue
        content = message.content or ''
        lengths.append(len(content))
        per_name[names.get(message.tool_call_id, 'unknown')] += len(content)
        hashes.append(fingerprint(content)['sha256'])
        try:
            data = json.loads(content).get('data', {})
            document_id = data.get('document_reference', {}).get('document_id')
            if document_id: docs.append(document_id)
        except (ValueError, AttributeError, TypeError):
            pass
    return dict(message_count=len(messages), role_counts=dict(roles),
        tool_result_chars=sum(lengths), tool_result_chars_by_name=dict(per_name),
        duplicate_tool_result_count=len(hashes)-len(set(hashes)),
        repeated_document_result_count=len(docs)-len(set(docs)),
        tool_results_at_char_limit=sum(n>=max_tool_result_chars for n in lengths))
