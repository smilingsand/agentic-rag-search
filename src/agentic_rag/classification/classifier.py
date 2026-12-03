"""LLM payload parsing, application-owned provenance and A2.1 validation."""

import json
import unicodedata

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaValidationError

from agentic_rag.llm.base import LLMClient, LLMRequest
from agentic_rag.llm.config import LLMConfig
from .models import validate_classification
from .prompts import ClassificationPayload, PROMPT_VERSION, build_prompts, payload_schema
from .taxonomy import Taxonomy


class ClassificationError(Exception):
    def __init__(self, code: str, response=None):
        self.code = code
        self.response = response
        super().__init__(code)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate JSON key')
        value[key] = item
    return value


def validate_metadata_quality(value):
    """Pilot quality checks shared by generation and existing-file validation."""
    names = [unicodedata.normalize('NFKC', entity.name).strip().casefold() for entity in value.entities]
    if (not 50 <= len(value.summary.split()) <= 120 or not 3 <= len(value.search_hints) <= 6
            or len(names) != len(set(names)) or len(value.search_hints) != len(set(value.search_hints))):
        raise ValueError('Invalid summary/hints counts or duplicate entities/hints')


def classify_document(client: LLMClient, config: LLMConfig, source: dict, markdown: str,
                      taxonomy: Taxonomy, validator: Draft202012Validator):
    system, user = build_prompts(markdown, taxonomy)
    generation = config.classification
    request = LLMRequest(system_prompt=system, user_prompt=user, model=config.api.model,
                         timeout_seconds=config.api.timeout_seconds, temperature=generation.temperature,
                         max_output_tokens=generation.max_output_tokens, response_format=generation.response_format,
                         response_schema=payload_schema(taxonomy) if generation.response_format == 'json_schema' else None)
    response = client.complete(request)
    try:
        if response.provider != config.api.provider or response.model != config.api.model:
            raise ValueError
        text = response.content.strip()
        if text.startswith('```json\n') and text.endswith('\n```'):
            text = text[8:-4]
        payload = ClassificationPayload.model_validate(json.loads(text, object_pairs_hook=_unique_object))
        validate_metadata_quality(payload)
        # All provenance and derived data are application-owned, never accepted from model text.
        result = validate_classification(dict(
            document_id=source['document_id'], source_sha256=source['sha256'], taxonomy_version=taxonomy.version,
            title=payload.title, summary=payload.summary,
            classification=dict(selected_tag_ids=payload.selected_tag_ids.model_dump()),
            entities=[entity.model_dump() for entity in payload.entities], search_hints=payload.search_hints,
            classifier=dict(provider=response.provider, model=response.model, prompt_version=PROMPT_VERSION),
            review=dict(status='pending', flags=['automated_classification', 'human_review_required'] +
                        (['pdf_layout_not_visually_verified'] if source.get('source_format') == 'pdf' else [])),
        ), taxonomy, manifest_record=source)
        validator.validate(result.model_dump(mode='json'))
    except (ValueError, TypeError, AttributeError, KeyError, SchemaValidationError):
        raise ClassificationError('INVALID_CLASSIFICATION', response) from None
    return result, response
