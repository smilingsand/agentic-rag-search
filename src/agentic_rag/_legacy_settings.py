"""Process-only settings for private historical execution and tests."""
import os

ALLOWED_KB = 'ARP_INDEX_ALLOWED_KB'
NAMESPACE = 'ARP_INDEX_NAMESPACE'
OPENSEARCH_URL = 'ARP_OPENSEARCH_URL'
CLUSTER_UUID = 'ARP_OPENSEARCH_CLUSTER_UUID'
SYNTHETIC_OWNER_TOKEN = 'B3_SYNTHETIC_OWNER_TOKEN'


def read(name: str) -> str | None:
    return os.environ.get(name)
