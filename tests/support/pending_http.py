"""Mock-only OpenSearch HTTP bridge for the existing offline Pending workflow.

This cannot issue production evidence and accepts only an explicit mock HTTP
transport. It exercises M3-A under the existing offline verifier.
"""
import httpx

from agentic_rag.indexing.generation_http import M3AOpenSearch
from agentic_rag.indexing.generation_documents import index_spec
from agentic_rag.publication.service import PublicationService


class MockPendingOpenSearchIO:
    cluster_uuid = 'pending-http-mock-cluster'

    def __init__(self, transport):
        if type(transport) is not httpx.MockTransport:
            raise ValueError('Exact MockTransport required; live OpenSearch is forbidden')
        self.transport = transport
        self.service = None
        self.clients = {}

    def bind(self, service):
        if (self.service is not None or type(service) is not PublicationService
                or service._mode != 'offline-test' or service._backend.io is not self):
            raise ValueError('Exact isolated offline publication service required')
        self.service = service

    def _client(self, target):
        client = self.clients.get(target.physical_index_name)
        if client is None or (client.kb_id, client.publication_id, client.generation_id,
                              client.namespace, client.cluster_uuid, client.index,
                              client.manifest.sha256) != (
                target.kb_id, target.publication_id, target.generation_id,
                target.namespace, target.cluster_uuid, target.physical_index_name,
                target.manifest_sha256):
            raise ValueError('Unbound or different mock target')
        return client

    def create(self, target, mapping):
        if self.service is None or target.cluster_uuid != self.cluster_uuid or mapping != index_spec():
            raise ValueError('Unbound mock or invalid target')
        if target.physical_index_name in self.clients:
            raise ValueError('Index target already attempted')
        client = M3AOpenSearch(service=self.service, kb_id=target.kb_id,
            publication_id=target.publication_id, generation_id=target.generation_id,
            environment='offline-test', namespace=target.namespace,
            url='http://127.0.0.1:9200', cluster_uuid=self.cluster_uuid, transport=self.transport)
        self.clients[target.physical_index_name] = client
        info = client.create(mapping)
        return info['settings']['index']['uuid']

    def write(self, target, uuid, documents):
        client = self._client(target)
        for start in range(0, len(documents), 500):
            keys = sorted(documents)[start:start + 500]
            client.bulk_create(uuid, {key: documents[key] for key in keys})
        client.refresh(uuid)

    def seal(self, target, uuid):
        self._client(target).seal(uuid)

    def read(self, target):
        client = self._client(target)
        uuid = client._created_uuid
        info = client._target(uuid)
        settings = info['settings']['index']
        sealed = str(settings.get('blocks', {}).get('write', False)).lower() == 'true'
        if sealed != client._sealed:
            raise ValueError('Mock write block state differs')
        documents = client._visible_documents(uuid)
        client._target(uuid)
        return {'target': target.model_dump(), 'uuid': uuid, 'sealed': sealed,
                'mapping': index_spec(), 'documents': documents, 'errors': []}

    def close(self):
        for client in self.clients.values():
            client.close()
