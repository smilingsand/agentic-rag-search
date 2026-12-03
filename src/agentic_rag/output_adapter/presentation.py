"""Presentation checks migrated verbatim in order and meaning from user_answer."""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class PresentationContext:
    citations: tuple[dict, ...]
    finish_reason: str = 'stop'
    has_tool_calls: bool = False
    retries: int = 0


@dataclass(frozen=True)
class PresentationData:
    answer_text: str
    citation_ids: list[str]
    citations: list[dict]


class PresentationProtocol:
    name = 'presentation'
    normalize_controls = True

    def validate(self, obj, error, context):
        expected = {c['citation_id']: c for c in context.citations}
        if context.finish_reason != 'stop' or context.has_tool_calls or context.retries:
            return 'PRESENTATION_RESPONSE_INVALID'
        elif error or set(obj) != {'answer_text', 'citation_ids'}:
            return 'PRESENTATION_FORMAT_INVALID'
        elif not isinstance(obj['answer_text'], str) or not obj['answer_text'].strip():
            return 'PRESENTATION_EMPTY'
        elif (not isinstance(obj['citation_ids'], list) or any(type(cid) is not str for cid in obj['citation_ids'])
              or len(obj['citation_ids']) != len(set(obj['citation_ids']))):
            return 'PRESENTATION_CITATIONS_INVALID'
        elif (set(obj['citation_ids']) != set(expected)
              or set(re.findall(r'\[([^\[\]\r\n]+)\]', obj['answer_text'])) != set(obj['citation_ids'])
              or any(c in re.sub(r'\[C[1-9][0-9]*\]', '', obj['answer_text']) for c in '[]')):
            return 'PRESENTATION_CITATIONS_INVALID'
        return None

    def assemble(self, obj, context):
        expected = {c['citation_id']: c for c in context.citations}
        return PresentationData(answer_text=obj['answer_text'].strip(), citation_ids=list(obj['citation_ids']),
                                citations=[expected[cid] for cid in obj['citation_ids']])
