"""Private settings loader for retained historical auxiliary implementations."""
from dataclasses import replace
from pathlib import Path

from .config import ConfigurationError, checked_local_path, load_settings, runtime_environment


def load_legacy_settings():
    settings = load_settings()
    values = runtime_environment(root=settings.project_root)
    def value(name, default):
        return str(values.get(name) or default).strip()
    def path(name, default):
        return checked_local_path(settings.project_root, Path(value(name, default)).expanduser())
    try:
        timeout = int(value('OPENSEARCH_REQUEST_TIMEOUT', '30'))
        if not 1 <= timeout <= 120:
            raise ValueError
    except ValueError:
        raise ConfigurationError('OPENSEARCH_REQUEST_TIMEOUT must be an integer in 1..120') from None
    return replace(settings,
        source_web_dir=path('RAG_SOURCE_WEB_DIR', 'source-web'),
        source_pdf_dir=path('RAG_SOURCE_PDF_DIR', 'source-pdf'),
        output_dir=path('RAG_OUTPUT_DIR', 'output'),
        opensearch_index_prefix=value('OPENSEARCH_INDEX_PREFIX', 'arp-dev-'),
        opensearch_document_index=value('OPENSEARCH_DOCUMENT_INDEX', 'arp-dev-tangerine-documents-v1'),
        opensearch_expected_node=value('OPENSEARCH_EXPECTED_NODE', 'rag-opensearch'),
        opensearch_request_timeout=timeout)
