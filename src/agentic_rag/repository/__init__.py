"""Read-only document access foundation, independent of retrieval providers."""
from .base import DocumentRepository
from .errors import RepositoryError
from .local import LocalFileDocumentRepository
from .models import (DocumentReference, DocumentRecord, DocumentPosition,
                     EvidenceReference, MarkdownContent, IntegrityReport)

__all__=['DocumentRepository','LocalFileDocumentRepository','RepositoryError','DocumentReference',
         'DocumentRecord','DocumentPosition','EvidenceReference','MarkdownContent','IntegrityReport']
