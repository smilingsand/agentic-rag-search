"""Business collection deletion derives solely from committed activation.

Historical identities and bytes remain available to pinned publications.
Pending or conflicting deletion candidates never release a name.
"""
from .repositories import RegistryConflict


def withdrawn_ids(db, kb_id):
    return frozenset(row[0] for row in db.execute('''
        SELECT d.document_id FROM candidate_deletions d
        JOIN activation_operations a ON a.kb_id=d.kb_id
          AND a.candidate_publication_id=d.publication_id
        WHERE d.kb_id=? AND a.result_status='activated' ''', (kb_id,)))


def candidate_deletions(db, kb_id, publication_id):
    return tuple(row[0] for row in db.execute('''SELECT document_id FROM candidate_deletions
        WHERE kb_id=? AND publication_id=?''', (kb_id, publication_id)))


def assert_available(db, kb_id, document_id):
    if document_id in withdrawn_ids(db, kb_id):
        raise RegistryConflict('Document is deleted from the effective collection; use insert for a new identity')


def validate_delete_target(db, kb_id, document_id, expected_head):
    """Only an exact member of the expected ACTIVE view may be withdrawn."""
    assert_available(db, kb_id, document_id)
    head = db.execute('SELECT active_publication_id,revision FROM kb_heads WHERE kb_id=?', (kb_id,)).fetchone()
    if head is None or tuple(head) != (expected_head.active_publication_id, expected_head.revision):
        raise RegistryConflict('Delete Head changed')
    members = {r[0] for r in db.execute('''SELECT document_id FROM publication_entries
        WHERE kb_id=? AND publication_id=?''', (kb_id, head[0]))}
    if document_id not in members:
        raise RegistryConflict('Delete target is not in the active Publication')
    if len(members) <= 1:
        raise RegistryConflict('Cannot delete the last published document')
