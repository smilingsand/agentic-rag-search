"""Read one unambiguous M1 document-version chain without sorting IDs."""
from agentic_rag.registry import RegistryConflict


def latest_version(db, kb_id, document_id):
    rows = db.execute('SELECT version_id, previous_version_id, source_sha256 FROM document_versions WHERE kb_id=? AND document_id=?',
                      (kb_id, document_id)).fetchall()
    if not rows:
        return None
    nodes = {row['version_id']: row for row in rows}
    roots = [row for row in rows if row['previous_version_id'] is None]
    if len(roots) != 1:
        raise RegistryConflict('Document version history has multiple or missing roots')
    children = {}
    for row in rows:
        previous = row['previous_version_id']
        if previous is not None:
            if previous not in nodes or previous in children:
                raise RegistryConflict('Document version history is broken or forked')
            children[previous] = row['version_id']
    current = roots[0]['version_id']
    visited = set()
    while current in children:
        if current in visited:
            raise RegistryConflict('Document version history contains a cycle')
        visited.add(current)
        current = children[current]
    visited.add(current)
    if len(visited) != len(nodes):
        raise RegistryConflict('Document version history is disconnected')
    return nodes[current]
