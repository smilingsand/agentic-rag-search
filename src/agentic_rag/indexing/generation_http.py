"""M3-A isolated HTTP transport for a single dedicated OpenSearch index.

This adapter does not issue Publication READY evidence. Callers must supply a
separately approved target and must not use it until production integration is
reviewed. No delete, alias mutation, wildcard, or generic request interface.
"""
from agentic_rag.query_timing import timed
import ipaddress
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit
import httpx
from .generation_documents import index_spec, materialize, compare_documents
from .opensearch import normalized_mapping
from agentic_rag.publication.service import PublicationService, physical_index_name
from agentic_rag.registry.publications import PublicationRepositories
from agentic_rag.publication.manifest import canonical, digest


class M3AHTTPError(RuntimeError):
    pass


@dataclass(frozen=True)
class IndexAudit:
    """Diagnostic readback only; never M2 IndexEvidence or READY."""
    cluster_uuid: str
    index_uuid: str
    physical_index_name: str
    manifest_sha256: str
    unit_set_sha256: str
    mapping_settings_sha256: str
    document_count: int
    observed_mapping_settings_sha256: str = ''
    observed_documents_sha256: str = ''


class M3AOpenSearch:
    def __init__(self, *, service, kb_id, publication_id, generation_id,
                 environment, namespace, url, cluster_uuid, transport=None, timeout=10.0,
                 _query_only=False):
        if type(service) is not PublicationService:
            raise M3AHTTPError('Formal PublicationService required')
        self.service, self.kb_id, self.publication_id = service, kb_id, publication_id
        self.generation_id, self.environment, self.namespace = generation_id, environment, namespace
        self._query_only = _query_only
        self.manifest = (service._get_manifest_graph(kb_id, publication_id) if _query_only
                         else service.get_manifest(kb_id, publication_id))
        if (self.manifest.generation.generation_id != generation_id
                or self.manifest.definition.backend != 'opensearch'
                or self.manifest.definition.strategy != 'bm25'
                or self.manifest.generation.physical_index_name != physical_index_name(
                    self.manifest.definition, self.manifest.generation.generation_number)):
            raise M3AHTTPError('Candidate generation identity mismatch')
        index = self.manifest.generation.physical_index_name
        self._check_candidate()
        if not isinstance(cluster_uuid, str) or not cluster_uuid or cluster_uuid in ('_na_', '*'):
            raise M3AHTTPError('Trusted cluster UUID required')
        p = urlsplit(url)
        try:
            local = p.hostname == 'localhost' or ipaddress.ip_address(p.hostname).is_loopback
            port = p.port
        except ValueError:
            local, port = False, None
        if not local or p.scheme != 'http' or p.path not in ('', '/') or p.query or p.fragment or p.username is not None:
            raise M3AHTTPError('Only an explicit local endpoint is allowed')
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 30:
            raise M3AHTTPError('Invalid timeout')
        self.index, self.cluster_uuid = index, cluster_uuid
        self._created_uuid = None
        self._sealed = False
        self._build_attempted = False
        self._poisoned = False
        self._written_ids = set()
        self.http = httpx.Client(base_url=f'http://{p.hostname}:{port or 80}', transport=transport,
                                 timeout=timeout, trust_env=False, follow_redirects=False)

    @classmethod
    def reopen_sealed(cls, *, expected_manifest_sha256, expected_index_uuid, **kwargs):
        """Bind an existing sealed candidate for readback only after a restart.

        The two expected values must come from a trusted, pinned operation, not
        from index discovery. This is not an M2 READY evidence provider.
        """
        if (not isinstance(expected_manifest_sha256, str)
                or not re.fullmatch(r'[0-9a-f]{64}', expected_manifest_sha256)
                or not isinstance(expected_index_uuid, str)
                or not expected_index_uuid or expected_index_uuid in ('_na_', '*')):
            raise M3AHTTPError('Pinned manifest hash and index UUID required')
        client = cls(**kwargs)
        try:
            if client.manifest.sha256 != expected_manifest_sha256:
                raise M3AHTTPError('Pinned manifest does not match candidate')
            info = client.describe()
            if info['settings']['index']['uuid'] != expected_index_uuid:
                raise M3AHTTPError('Physical index UUID changed')
            client._check_config(info)
            client._created_uuid = expected_index_uuid
            # A recovered adapter must never create, bulk, refresh or seal.
            client._sealed = True
            client._build_attempted = True
            client._check_write_block(expected_index_uuid)
            return client
        except Exception:
            client.close()
            raise

    def revalidate_sealed(self, index_uuid, *, require_current=True):
        """Re-read a pinned full-KB candidate without modifying the index.

        Returns an observation, not authenticated evidence or authority to
        publish. Privileged cluster users can remove a write block later.
        """
        from .full_kb_candidate import assert_candidate_current
        if type(require_current) is not bool:
            raise ValueError('Explicit boolean current-selection policy required')
        if require_current:
            assert_candidate_current(self.service, self.manifest)
        observed_spec, observed_docs = self._observe_sealed(index_uuid)
        if require_current:
            assert_candidate_current(self.service, self.manifest)
        return IndexAudit(cluster_uuid=self.cluster_uuid, index_uuid=index_uuid,
                          physical_index_name=self.index, manifest_sha256=self.manifest.sha256,
                          unit_set_sha256=self.manifest.unit_set_sha256,
                          mapping_settings_sha256=digest(canonical(index_spec())),
                          document_count=len(observed_docs),
                          observed_mapping_settings_sha256=digest(canonical(observed_spec)),
                          observed_documents_sha256=digest(canonical(observed_docs)))

    def _check_candidate(self):
        with self.service.registry.connection() as db:
            env = self.service._environment(PublicationRepositories(db))
            if env['mode'] != self.environment or env['namespace'] != self.namespace:
                raise M3AHTTPError('Registry environment or namespace mismatch')
        load = self.service._get_manifest_graph if self._query_only else self.service.get_manifest
        if load(self.kb_id, self.publication_id) != self.manifest:
            raise M3AHTTPError('Candidate changed')

    def build(self):
        """Build a candidate index; never issues READY or activates a Head."""
        if self._query_only or self._build_attempted or self._poisoned:
            raise M3AHTTPError('Build was already attempted; inspect and use a new Generation')
        self._build_attempted = True
        try:
            docs = materialize(self.service, kb_id=self.kb_id,
                               publication_id=self.publication_id, generation_id=self.generation_id)
            if not docs or len(docs) > 9999:
                raise M3AHTTPError('Candidate must contain 1..9999 Units for bounded audit')
            # Only this build owns the verified snapshot. Encode values before
            # any HTTP callback can retain/mutate the materializer's dictionaries.
            binding = (self.kb_id, self.publication_id, self.generation_id, self.manifest.sha256)
            snapshot = tuple((key, canonical(value)) for key, value in sorted(docs.items()))
            expected_ids = frozenset(docs)
            del docs
            info = self.create(index_spec())
            self._check_config(info)
            uuid = info['settings']['index']['uuid']
            sent = set()
            for offset in range(0, len(snapshot), 500):
                if binding != (self.kb_id, self.publication_id, self.generation_id, self.manifest.sha256):
                    raise M3AHTTPError('Build snapshot binding changed')
                batch = {key: json.loads(value) for key, value in snapshot[offset:offset + 500]}
                if sent.intersection(batch):
                    raise M3AHTTPError('Duplicate build batch')
                if self._bulk_create_verified(uuid, batch) != len(batch):
                    raise M3AHTTPError('Build batch was not fully acknowledged')
                sent.update(batch)
            if sent != expected_ids:
                raise M3AHTTPError('Build snapshot coverage is incomplete')
            self.refresh(uuid)
            self._check_candidate()
            return uuid
        except Exception:
            self._poisoned = True
            raise

    def build_and_audit(self):
        """Create, read back, seal and recheck a full-KB candidate.

        Invoking this method performs external writes. Its result is a
        diagnostic, never production READY or permission to publish.
        """
        from .full_kb_candidate import assert_candidate_current
        try:
            assert_candidate_current(self.service, self.manifest)
            index_uuid = self.build()
            self.seal(index_uuid)
            # One final complete content comparison, bracketed by the existing
            # UUID/mapping/write-block checks. This is diagnostic, not READY.
            observed_spec, observed_docs = self._observe_sealed(index_uuid)
            assert_candidate_current(self.service, self.manifest)
            return IndexAudit(cluster_uuid=self.cluster_uuid, index_uuid=index_uuid,
                              physical_index_name=self.index, manifest_sha256=self.manifest.sha256,
                              unit_set_sha256=self.manifest.unit_set_sha256,
                              mapping_settings_sha256=digest(canonical(index_spec())), document_count=len(observed_docs),
                              observed_mapping_settings_sha256=digest(canonical(observed_spec)),
                              observed_documents_sha256=digest(canonical(observed_docs)))
        except Exception:
            self._poisoned = True
            raise

    @staticmethod
    def _check_config(info):
        spec = index_spec()
        settings = info.get('settings', {}).get('index', {})
        if (normalized_mapping(info.get('mappings')) != normalized_mapping(spec['mappings'])
                or str(settings.get('number_of_shards')) != '1'
                or str(settings.get('number_of_replicas')) != '0'
                or settings.get('analysis') or settings.get('similarity')
                or settings.get('default_pipeline', '_none') != '_none'
                or settings.get('final_pipeline', '_none') != '_none'):
            raise M3AHTTPError('Mapping or relevant settings mismatch')

    def verify_visible(self, index_uuid):
        """Compare all visible hits for small candidates; not READY evidence."""
        self._visible_documents(index_uuid)
        return True

    def _visible_documents(self, index_uuid):
        """Return only the exact manifest-matched, completely enumerated payload."""
        expected = materialize(self.service, kb_id=self.kb_id,
                               publication_id=self.publication_id, generation_id=self.generation_id)
        if len(expected) > 9999:
            raise M3AHTTPError('Candidate exceeds bounded one-page audit')
        self._check_config(self._target(index_uuid))
        result = self.search_page(index_uuid, {'size': len(expected) + 1, 'track_total_hits': True,
                                               'query': {'match_all': {}}, 'sort': ['_doc']})
        hits = result.get('hits', {})
        total, rows = hits.get('total', {}), hits.get('hits')
        if (not isinstance(total, dict) or total.get('relation') != 'eq'
                or type(total.get('value')) is not int or total['value'] != len(expected)
                or not isinstance(rows, list) or len(rows) != len(expected)):
            raise M3AHTTPError('Visible result is incomplete or has unexpected documents')
        observed = {}
        for row in rows:
            if (not isinstance(row, dict) or row.get('_index') != self.index
                    or not isinstance(row.get('_id'), str) or row['_id'] in observed
                    or not isinstance(row.get('_source'), dict)):
                raise M3AHTTPError('Invalid or duplicate search hit')
            observed[row['_id']] = row['_source']
        try:
            compare_documents(expected, observed)
        except ValueError as exc:
            raise M3AHTTPError('Visible index does not match candidate') from exc
        self._target(index_uuid)
        self._check_candidate()
        return dict(sorted(observed.items()))

    def close(self):
        self.http.close()

    @timed('backend_http_ms','backend_round_trips')
    def _send(self, method, path, *, body=None, content=None, missing=False, params=None):
        try:
            headers = {'content-type': 'application/x-ndjson'} if content is not None else None
            r = self.http.request(method, path, json=body, content=content, headers=headers, params=params)
            if r.status_code == 404 and missing:
                return None
            r.raise_for_status()
            obj = r.json()
            if not isinstance(obj, dict):
                raise M3AHTTPError('Malformed response')
            return obj
        except (httpx.HTTPError, ValueError) as exc:
            raise M3AHTTPError('OpenSearch request failed or state unknown') from exc

    def cluster(self):
        result = self._send('GET', '/')
        if result.get('cluster_uuid') != self.cluster_uuid or result.get('version', {}).get('distribution') != 'opensearch':
            raise M3AHTTPError('Cluster identity mismatch')
        return result

    def describe(self, *, missing=False):
        self.cluster()
        result = self._send('GET', '/' + self.index, missing=missing)
        if result is None:
            return None
        if set(result) != {self.index} or not isinstance(result[self.index], dict) or result[self.index].get('aliases') != {}:
            raise M3AHTTPError('Target is an alias, missing aliases, or ambiguous')
        info = result[self.index]
        identity = info.get('settings', {}).get('index', {}).get('uuid')
        if not isinstance(identity, str) or not identity or identity == '_na_':
            raise M3AHTTPError('Index UUID missing')
        return info

    def create(self, spec):
        if self._query_only or self._poisoned or self._created_uuid is not None:
            raise M3AHTTPError('Index creation already attempted or state uncertain')
        self._check_candidate()
        if spec != index_spec():
            raise M3AHTTPError('Unapproved mapping or settings')
        if self.describe(missing=True) is not None:
            raise M3AHTTPError('Target already exists')
        try:
            result = self._send('PUT', '/' + self.index, body=spec)
            if result.get('acknowledged') is not True:
                raise M3AHTTPError('Create not acknowledged')
            info = self.describe()
            self._created_uuid = info['settings']['index']['uuid']
            return info
        except Exception:
            self._poisoned = True
            raise

    def _target(self, index_uuid):
        self._check_candidate()
        if self._created_uuid is None or index_uuid != self._created_uuid:
            raise M3AHTTPError('Index was not created by this adapter instance')
        info = self.describe()
        if info['settings']['index']['uuid'] != index_uuid:
            raise M3AHTTPError('Physical index UUID changed')
        self._check_config(info)
        return info

    def bulk_create(self, index_uuid, documents):
        if self._query_only or self._sealed or self._poisoned:
            raise M3AHTTPError('Adapter is sealed; writes are forbidden')
        if not isinstance(documents, dict) or len(documents) > 500:
            raise M3AHTTPError('Invalid bulk batch')
        # Validate the same private copy that will be serialized for the POST.
        try:
            documents = json.loads(canonical(documents))
        except (TypeError, ValueError) as exc:
            raise M3AHTTPError('Invalid bulk document payload') from exc
        expected = materialize(self.service, kb_id=self.kb_id,
                               publication_id=self.publication_id, generation_id=self.generation_id)
        if any(key not in expected or expected[key] != value for key, value in documents.items()):
            raise M3AHTTPError('Bulk data differs from registered candidate')
        self._bulk_create_verified(index_uuid, documents)

    def _bulk_create_verified(self, index_uuid, documents):
        """Private sink for build-owned slices or the checked public batch API.

        No expected-documents override is exposed. Independent bulk_create calls
        must still materialize/compare the complete formal candidate above.
        """
        if self._query_only or self._sealed or self._poisoned:
            raise M3AHTTPError('Adapter is sealed; writes are forbidden')
        if not isinstance(documents, dict) or not documents or len(documents) > 500:
            raise M3AHTTPError('Invalid bulk batch')
        if self._written_ids.intersection(documents):
            raise M3AHTTPError('Duplicate bulk Unit')
        lines = []
        for key, source in sorted(documents.items()):
            if not re.fullmatch(r'u-[0-9a-f]{64}', key) or not isinstance(source, dict):
                raise M3AHTTPError('Invalid Unit document')
            lines.extend((json.dumps({'create': {'_index': self.index, '_id': key}}, separators=(',', ':')),
                          json.dumps(source, ensure_ascii=False, separators=(',', ':'))))
        payload = ('\n'.join(lines) + '\n').encode('utf-8')
        if not documents or len(payload) > 5 * 1024 * 1024:
            raise M3AHTTPError('Empty or oversized bulk')
        self._target(index_uuid)
        try:
            result = self._send('POST', '/_bulk', content=payload)
            items = result.get('items')
            if result.get('errors') is not False or not isinstance(items, list) or len(items) != len(documents):
                raise M3AHTTPError('Bulk not fully confirmed')
            for expected, entry in zip(sorted(documents), items):
                row = entry.get('create', {}) if isinstance(entry, dict) else {}
                if row.get('_index') != self.index or row.get('_id') != expected or row.get('status') != 201:
                    raise M3AHTTPError('Bulk item mismatch')
        except Exception:
            # The server may have accepted a prefix even if the response failed.
            self._poisoned = True
            raise
        self._written_ids.update(documents)
        return len(items)

    def seal(self, index_uuid):
        """Set a write block. This alone cannot grant production READY."""
        if self._query_only or self._sealed or self._poisoned:
            raise M3AHTTPError('Adapter is already sealed')
        self._target(index_uuid)
        # An uncertain response cannot be treated as permission to resume writes.
        self._sealed = True
        response = self._send('PUT', '/' + self.index + '/_settings',
                              body={'index': {'blocks': {'write': True}}})
        if response.get('acknowledged') is not True:
            raise M3AHTTPError('Write block not acknowledged')
        self._check_write_block(index_uuid)

    def _check_write_block(self, index_uuid):
        info = self._target(index_uuid)
        block = info.get('settings', {}).get('index', {}).get('blocks', {}).get('write')
        if block is not True and block != 'true':
            raise M3AHTTPError('Index write block is missing')
        return info

    def verify_sealed(self, index_uuid):
        """Recheck identity and full visible contents around the write block.

        This is a diagnostic only: write blocks can be removed by privileged
        clients and it cannot grant production READY.
        """
        if not self._sealed:
            raise M3AHTTPError('Adapter has not sealed this index')
        self._check_write_block(index_uuid)
        self.verify_visible(index_uuid)
        self._check_write_block(index_uuid)
        return True

    def _observe_sealed(self, index_uuid):
        """Compare complete contents once between identity/write-block checks."""
        if not self._sealed:
            raise M3AHTTPError('Adapter has not sealed this index')
        def actual(info):
            settings = info['settings']['index']
            return {'mappings': normalized_mapping(info['mappings']),
                    'number_of_shards': str(settings['number_of_shards']),
                    'number_of_replicas': str(settings['number_of_replicas']),
                    'analysis': settings.get('analysis') or {},
                    'similarity': settings.get('similarity') or {},
                    'default_pipeline': settings.get('default_pipeline', '_none'),
                    'final_pipeline': settings.get('final_pipeline', '_none'),
                    'write_block': str(settings['blocks']['write']).lower()}
        before = actual(self._check_write_block(index_uuid))
        observed = self._visible_documents(index_uuid)
        after = actual(self._check_write_block(index_uuid))
        if before != after:
            raise M3AHTTPError('Observed mapping/settings changed during audit')
        self._check_candidate()
        return after, observed

    def refresh(self, index_uuid):
        if self._query_only or self._sealed or self._poisoned:
            raise M3AHTTPError('Adapter is sealed; refresh is forbidden')
        self._target(index_uuid)
        result = self._send('POST', '/' + self.index + '/_refresh')
        if result.get('_shards', {}).get('failed') != 0:
            raise M3AHTTPError('Refresh incomplete')

    def search_page(self, index_uuid, body):
        if self._query_only:
            self._check_write_block(index_uuid)
        else:
            self._target(index_uuid)
        result = self._send('POST', '/' + self.index + '/_search', body=body)
        if result.get('timed_out') is not False or result.get('_shards', {}).get('failed') != 0:
            raise M3AHTTPError('Search incomplete')
        if self._query_only:
            self._check_write_block(index_uuid)
        return result
