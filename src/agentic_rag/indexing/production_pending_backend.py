"""Isolated production Pending IndexGeneration backend.

This backend grants evidence only after M3-A re-reads an exact, sealed target.
It is restricted to a marked, explicitly enabled codex Registry and loopback.
"""
import httpx
import ipaddress
from urllib.parse import urlsplit

from agentic_rag.indexing.generation_http import M3AOpenSearch, M3AHTTPError
from agentic_rag.indexing.generation_documents import index_spec
from agentic_rag.indexing.offline_generation import IndexTarget
from agentic_rag.publication.index_validation import ProductionIndexEvidence, check_evidence
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry.pending_production_schema import check_scope


class ProductionPendingBackend:
    def __init__(self, preparation, *, url, namespace, cluster_uuid, enabled, _transport=None):
        if enabled is not True:
            raise ValueError('Explicit production indexing authorization required')
        if _transport is not None and type(_transport) is not httpx.MockTransport:
            raise ValueError('Only explicit MockTransport is accepted for tests')
        try:
            parsed = urlsplit(url)
            local = parsed.hostname == 'localhost' or ipaddress.ip_address(parsed.hostname).is_loopback
            port = parsed.port
        except (ValueError, TypeError):
            raise ValueError('Explicit loopback HTTP endpoint required') from None
        if (not local or parsed.scheme != 'http' or parsed.username is not None
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise ValueError('Explicit loopback HTTP endpoint required')
        self.preparation = preparation
        self.service = preparation.pub
        self.store = self.service.store
        self.namespace, self.cluster_uuid, self.url = namespace, cluster_uuid, url
        self.transport = _transport
        self.clients = {}
        self.index_uuid = None
        check_scope(self.service, namespace, cluster_uuid)
        if preparation.pending._production_scope != (namespace, cluster_uuid):
            raise ValueError('Production Pending scope mismatch')
        if self.service._backend is not None:
            raise ValueError('Publication backend already bound')
        self.io = self
        self.service._backend = self

    def target(self, manifest, namespace):
        if namespace != self.namespace:
            raise ValueError('Registry namespace differs')
        return IndexTarget(namespace=namespace, cluster_uuid=self.cluster_uuid, kb_id=manifest.kb_id,
            publication_id=manifest.publication_id, generation_id=manifest.generation.generation_id,
            physical_index_name=manifest.generation.physical_index_name, manifest_sha256=manifest.sha256)

    def _check_target(self, target):
        check_scope(self.service, self.namespace, self.cluster_uuid)
        # Contents are hashed by the adapter whenever it loads, writes or compares them.
        manifest = self.service._get_manifest_graph(target.kb_id, target.publication_id)
        if target != self.target(manifest, self.namespace):
            raise ValueError('Production target differs from frozen manifest')
        return manifest

    def create(self, target, mapping):
        manifest = self._check_target(target)
        if mapping != index_spec(manifest.definition.schema_version) or target.physical_index_name in self.clients:
            raise ValueError('Invalid mapping or repeated index creation')
        client = M3AOpenSearch(service=self.service, kb_id=target.kb_id,
            publication_id=target.publication_id, generation_id=target.generation_id,
            environment='production', namespace=self.namespace, url=self.url,
            cluster_uuid=self.cluster_uuid, transport=self.transport)
        self.clients[target.physical_index_name] = client
        # The physical name contains a namespace-dependent definition digest.
        # Permit only indices already registered for this exact definition.
        prefix = target.physical_index_name.rsplit('-g', 1)[0] + '-g'
        client.cluster()
        resolved = client._send('GET', '/_resolve/index/' + prefix + '*', params={'expand_wildcards':'all'})
        if (set(resolved) != {'indices','aliases','data_streams'} or resolved['aliases'] != []
                or resolved['data_streams'] != [] or not isinstance(resolved['indices'], list)):
            raise M3AHTTPError('Namespace ownership is uncertain')
        with self.service.registry.connection() as db:
            allowed = {r[0] for r in db.execute('SELECT physical_index_name FROM index_generations WHERE kb_id=? AND index_definition_id=?',
                (target.kb_id, manifest.definition.index_definition_id))}
        names = [row.get('name') for row in resolved['indices'] if isinstance(row, dict)]
        if (len(names) != len(resolved['indices']) or len(names) != len(set(names))
                or any(not isinstance(name, str) or not name.startswith(prefix) or name not in allowed for name in names)
                or target.physical_index_name in names):
            raise M3AHTTPError('Namespace contains an unowned or existing index')
        info = client.create(mapping)
        return info['settings']['index']['uuid']

    def _client(self, target):
        client = self.clients.get(target.physical_index_name)
        if client is None or (client.kb_id, client.publication_id, client.generation_id, client.namespace,
                client.cluster_uuid, client.index, client.manifest.sha256) != (target.kb_id, target.publication_id,
                target.generation_id, target.namespace, target.cluster_uuid, target.physical_index_name, target.manifest_sha256):
            raise ValueError('Unbound production target')
        return client

    def write(self, target, uuid, documents):
        client = self._client(target)
        client.write_all(uuid, documents)
        client.refresh(uuid)

    def seal(self, target, uuid):
        self._client(target).seal(uuid)

    def inspect(self, manifest, target, *, sealed, uuid=None):
        if target != self.target(manifest, self.namespace) or not uuid:
            raise ValueError('Production inspection identity is missing or changed')
        self._check_target(target)
        temporary = False
        if target.physical_index_name in self.clients:
            client = self._client(target)
            if client._created_uuid != uuid:
                raise ValueError('Production index UUID changed')
        else:
            if not sealed:
                raise ValueError('Cannot resume an unsealed production build')
            client = M3AOpenSearch.reopen_sealed(service=self.service, kb_id=target.kb_id,
                publication_id=target.publication_id, generation_id=target.generation_id,
                environment='production', namespace=self.namespace, url=self.url,
                cluster_uuid=self.cluster_uuid, transport=self.transport,
                expected_manifest_sha256=target.manifest_sha256, expected_index_uuid=uuid)
            temporary = True
        try:
            if not sealed:
                info = client._target(uuid)
                if str(info['settings']['index'].get('blocks', {}).get('write', False)).lower() != 'false':
                    raise ValueError('Unexpected index write block')
                client._visible_documents(uuid)
                return None
            if not client._sealed:
                raise ValueError('Production index is not sealed')
            observed_spec, observed_docs = client._observe_sealed(uuid)
            self.index_uuid = uuid
            evidence = ProductionIndexEvidence(environment='production', namespace=self.namespace,
                backend_id='opensearch-verified', backend_revision=digest(canonical({
                    'cluster_uuid':self.cluster_uuid, 'index_uuid':uuid, 'manifest_sha256':manifest.sha256,
                    'mapping_settings_sha256':digest(canonical(observed_spec)),
                    'documents_sha256':digest(canonical(observed_docs))})),
                kb_id=manifest.kb_id, publication_id=manifest.publication_id,
                generation_id=target.generation_id, physical_index_name=target.physical_index_name,
                manifest_sha256=manifest.sha256,
                generation_sha256=digest(canonical(dict(definition=manifest.definition.model_dump(),generation=manifest.generation.model_dump()))),
                unit_set_sha256=manifest.unit_set_sha256, cluster_uuid=self.cluster_uuid, index_uuid=uuid,
                observed_mapping_settings_sha256=digest(canonical(observed_spec)),
                observed_documents_sha256=digest(canonical(observed_docs)), document_count=len(observed_docs))
            return check_evidence(manifest, self.namespace, evidence, environment='production', backend=self)
        finally:
            if temporary:
                client.close()

    def close(self):
        for client in self.clients.values():
            client.close()
