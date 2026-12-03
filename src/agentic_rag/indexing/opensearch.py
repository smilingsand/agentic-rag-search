"""Small synchronous HTTPX client, restricted to an exact project index.

No deletion, aliases, redirects, ambient proxies or automatic write retries.
"""

import ipaddress
import re
from urllib.parse import unquote, urlsplit

import httpx

from agentic_rag.config import Settings
from .document_index import IndexDocument, IndexingError
from .mapping import document_mapping, index_definition


def safe_index(name: str) -> str:
    # Independent of configurable prefix: changing configuration cannot grant
    # permission to write old course indices, aliases, wildcards or API paths.
    if (not isinstance(name, str) or len(name.encode('utf-8')) > 255
            or not re.fullmatch(r'arp-dev-[a-z0-9](?:[a-z0-9-]*[a-z0-9])?', name)):
        raise IndexingError('INDEX_NAME_UNSAFE')
    return name


def normalized_mapping(value):
    if isinstance(value, dict):
        result = {key: normalized_mapping(item) for key, item in value.items()}
        if 'properties' in result:
            result.setdefault('type', 'object')
        return result
    return value


class OpenSearchClient:
    def __init__(self, settings: Settings, *, index=None, transport=None):
        self.index = safe_index(settings.opensearch_document_index if index is None else index)
        self.settings = settings
        parsed = urlsplit(settings.opensearch_url)
        try:
            local = parsed.hostname == 'localhost' or ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            local = False
        # Current authorization is for an existing local Docker instance only.
        if (not local or parsed.scheme not in {'http', 'https'} or parsed.path not in {'', '/'}
                or parsed.query or parsed.fragment):
            raise IndexingError('OPENSEARCH_ENDPOINT_UNSAFE')
        auth = None
        if parsed.username is not None:
            auth = (unquote(parsed.username), unquote(parsed.password or ''))
        host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
        self.http = httpx.Client(base_url=f'{parsed.scheme}://{host}:{parsed.port or (443 if parsed.scheme == "https" else 80)}',
                                 auth=auth, timeout=settings.opensearch_request_timeout,
                                 trust_env=False, follow_redirects=False, transport=transport)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.http.close()

    def request(self, method, path, *, body=None, params=None, missing_ok=False):
        # Internal routes only; callers cannot use this as a generic write API.
        safe_index(self.index)
        exact = '/' + self.index
        allowed = (method == 'GET' and path == '/') or (
            path.startswith(exact) and path[len(exact):] in {'', '/_mapping', '/_settings', '/_search', '/_count', '/_refresh'}
            and (method, path[len(exact):]) in {
                ('GET', ''), ('PUT', ''), ('GET', '/_mapping'), ('GET', '/_settings'),
                ('POST', '/_search'), ('GET', '/_count'), ('POST', '/_refresh')})
        if re.fullmatch(re.escape(exact) + r'/_doc/doc_[0-9a-f]{20}', path) and method in {'GET', 'PUT'}:
            allowed = True
        if not allowed:
            raise IndexingError('OPERATION_NOT_ALLOWED')
        if method == 'PUT' or (method == 'POST' and path == exact + '/_refresh'):
            # Resolve the target immediately before every mutation: a permitted
            # name must not be an alias for an old or unrelated index.
            description = self.request('GET', exact, missing_ok=True)
            if description is None:
                if (method, path) != ('PUT', exact):
                    raise IndexingError('INDEX_OR_DOCUMENT_NOT_FOUND')
            elif (set(description) != {self.index}
                    or not isinstance(description[self.index], dict)
                    or description[self.index].get('aliases')):
                raise IndexingError('INDEX_ALIAS_OR_TARGET_MISMATCH')
        try:
            response = self.http.request(method, path, json=body, params=params)
            if response.status_code == 404:
                if missing_ok:
                    return None
                raise IndexingError('INDEX_OR_DOCUMENT_NOT_FOUND')
            if response.status_code == 409:
                raise IndexingError('WRITE_CONFLICT')
            if response.status_code >= 300:
                raise IndexingError(f'OPENSEARCH_HTTP_{response.status_code}')
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError
            return result
        except httpx.TimeoutException:
            raise IndexingError('OPENSEARCH_TIMEOUT_STATE_UNCONFIRMED' if method == 'PUT'
                                else 'OPENSEARCH_TIMEOUT') from None
        except httpx.HTTPError:
            raise IndexingError('OPENSEARCH_CONNECTION_FAILED') from None
        except (ValueError, TypeError):
            raise IndexingError('OPENSEARCH_RESPONSE_INVALID') from None

    def verify_instance(self):
        data = self.request('GET', '/')
        if data.get('version', {}).get('distribution') != 'opensearch' or not data.get('cluster_uuid'):
            raise IndexingError('INSTANCE_NOT_OPENSEARCH')
        expected_uuid = self.settings.opensearch_expected_cluster_uuid
        if expected_uuid:
            if data['cluster_uuid'] != expected_uuid:
                raise IndexingError('INSTANCE_UUID_MISMATCH')
        elif data.get('name') != self.settings.opensearch_expected_node:
            raise IndexingError('INSTANCE_NODE_MISMATCH')
        return {name: data.get(name) for name in ('name', 'cluster_name', 'cluster_uuid', 'version')}

    def validate_index(self):
        description = self.request('GET', '/' + self.index, missing_ok=True)
        if description is None:
            return False
        if set(description) != {self.index} or description[self.index].get('aliases'):
            raise IndexingError('INDEX_ALIAS_OR_TARGET_MISMATCH')
        current = description[self.index]
        if normalized_mapping(current.get('mappings')) != normalized_mapping(document_mapping()):
            raise IndexingError('INDEX_MAPPING_VERSION_MISMATCH')
        settings = current.get('settings', {}).get('index', {})
        if (str(settings.get('number_of_shards')) != '1' or str(settings.get('number_of_replicas')) != '0'
                or settings.get('similarity') or settings.get('analysis')
                or settings.get('default_pipeline', '_none') != '_none'
                or settings.get('final_pipeline', '_none') != '_none'):
            raise IndexingError('INDEX_SETTINGS_MISMATCH')
        return True

    def ensure_index(self):
        if not self.validate_index():
            result = self.request('PUT', '/' + self.index, body=index_definition())
            if result.get('acknowledged') is not True:
                raise IndexingError('INDEX_CREATE_UNACKNOWLEDGED')
            if not self.validate_index():
                raise IndexingError('INDEX_CREATION_NOT_VISIBLE')

    def check_document_ids(self, expected):
        self.refresh()
        response = self.request('POST', '/' + self.index + '/_search', body={
            'size': 0, 'query': {'bool': {'must_not': [{'ids': {'values': sorted(expected)}}]}},
            'track_total_hits': True})
        self.complete_search(response)
        try:
            count = response['hits']['total']['value']
            if type(count) is not int or response['hits']['total']['relation'] != 'eq':
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise IndexingError('OPENSEARCH_RESPONSE_INVALID') from None
        if count != 0:
            raise IndexingError('INDEX_HAS_UNEXPECTED_DOCUMENTS')

    @staticmethod
    def complete_search(response):
        try:
            if response['timed_out'] or response['_shards']['failed']:
                raise IndexingError('SEARCH_INCOMPLETE')
        except (KeyError, TypeError):
            raise IndexingError('OPENSEARCH_RESPONSE_INVALID') from None

    def put_document(self, document: IndexDocument):
        # Revalidate public input even when a caller used model_construct.
        payload = IndexDocument.model_validate(document.model_dump()).model_dump(mode='json')
        path = '/' + self.index + '/_doc/' + document.document_id
        previous = self.request('GET', path, missing_ok=True)
        if previous is not None and previous.get('_source') == payload:
            return 'skipped'
        if previous is None:
            params = {'op_type': 'create'}
        else:
            try:
                params = {'if_seq_no': previous['_seq_no'], 'if_primary_term': previous['_primary_term']}
            except KeyError:
                raise IndexingError('OPENSEARCH_RESPONSE_INVALID') from None
        response = self.request('PUT', path, body=payload, params=params)
        if (response.get('result') not in {'created', 'updated'} or response.get('_id') != document.document_id
                or response.get('_shards', {}).get('failed') != 0):
            raise IndexingError('WRITE_RESULT_UNCONFIRMED')
        return 'indexed' if response['result'] == 'created' else 'updated'

    def refresh(self):
        response = self.request('POST', '/' + self.index + '/_refresh')
        if response.get('_shards', {}).get('failed') != 0:
            raise IndexingError('REFRESH_UNCONFIRMED')

    def count(self):
        response = self.request('GET', '/' + self.index + '/_count')
        if response.get('_shards', {}).get('failed') != 0 or type(response.get('count')) is not int:
            raise IndexingError('COUNT_UNCONFIRMED')
        return response['count']
