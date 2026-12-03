"""Complete C candidate input for a future publisher. This module only reads."""
from agentic_rag.domain.contracts import Id, KBHead, Model, Sha256, UnitRef, VersionRef
from agentic_rag.ingestion.c_pipeline import _identity
from agentic_rag.publication.manifest import ManifestEntry, Selection
from agentic_rag.registry import RegistryConflict


class CandidateSpec(Model):
    change_set_id: Id
    header_revision: int
    request_sha256: Sha256
    base: KBHead
    base_manifest_sha256: Sha256 | None
    entries: tuple[ManifestEntry, ...]

    @property
    def selections(self):
        return tuple(Selection(version=e.version.ref, revision_id=e.revision.revision_id,
                               units=tuple(u.ref for u in e.units), derived_assets=tuple(a.ref for a in e.derived_assets))
                     for e in self.entries)


def _ready_entry(repo, kb, doc, item):
    row = item.row
    ref = VersionRef(kb_id=kb, document_id=doc, version_id=row['new_version_id'])
    version = repo.get_document_version(ref)
    if version.source_sha256 != item.change.source_sha256:
        raise RegistryConflict('Candidate source hash differs from the request')
    revision = repo.get_processing_revision(ref, row['new_revision_id'])
    parts = (kb, doc, ref.version_id, revision.revision_id)
    asset = repo.get_derived_asset(kb, _identity('c-asset-', *parts))
    unit = repo.get_retrieval_unit(UnitRef(version=ref, content_revision_id=revision.revision_id,
                                          unit_id=_identity('c-unit-', *parts), content_asset=asset.ref))
    if unit.kind != 'whole_document' or unit.locator != 'whole' or unit.parent_unit_id is not None:
        raise RegistryConflict('Expected one exact Whole Document Unit')
    return ManifestEntry(document=repo.get_document(kb, doc), version=version, revision=revision,
                         derived_assets=(asset,), units=(unit,))


def _assemble(preparation, kb_id, cs):
    with preparation.read_batch(kb_id, cs) as (repo, batch):
        base = (preparation.pub._load(repo, kb_id, batch.head.active_publication_id, verify_files=False)
                if batch.head.active_publication_id is not None else None)
        return assemble_batch(repo, batch, base)


def assemble_batch(repo, batch, base):
    """Resolve the full selected graph in the caller's SQLite snapshot."""
    head = batch.head
    kb_id = head.kb_id
    cs = batch.header['change_set_id']
    base_hash = None
    members = {}
    if base is not None:
        base_hash = base.sha256
        members = {e.document.document_id: e for e in base.entries}
        if len(members) != len(base.entries) or not members:
            raise RegistryConflict('Empty or ambiguous published baseline')
    for doc, item in batch.items.items():
        change = item.change
        if item.row['item_state'] != 'ready':
            raise RegistryConflict('Every item in this ChangeSet must be ready')
        if change.action == 'insert':
            if doc in members:
                raise RegistryConflict('Insert identity is already present in the baseline')
        else:
            old = members.get(doc)
            if (old is None or old.version.ref != change.expected.version
                    or old.revision.revision_id != change.expected.revision_id):
                raise RegistryConflict('Exact expected member is absent from the sealed baseline')
        if change.action == 'delete':
            del members[doc]
        else:
            members[doc] = _ready_entry(repo, kb_id, doc, item)
    if not members:
        raise RegistryConflict('Empty publication is not enabled')
    return CandidateSpec(change_set_id=cs, header_revision=batch.header['revision'],
                         request_sha256=batch.header['request_sha256'], base=head,
                         base_manifest_sha256=base_hash, entries=tuple(members[k] for k in sorted(members)))


def build_candidate_spec(preparation, kb_id, change_set_id):
    """Bind verified bytes to the complete baseline-plus-batch graph at one revision."""
    spec = _assemble(preparation, kb_id, change_set_id)
    for entry in spec.entries:
        assets = [(entry.version.source_asset, 'source'), *((a.ref, a.kind) for a in entry.derived_assets)]
        for ref, kind in assets:
            if preparation.store.verify_asset(kb_id, ref).kind != kind:
                raise RegistryConflict('Candidate Asset kind differs from selected graph')
    if _assemble(preparation, kb_id, change_set_id) != spec:
        raise RegistryConflict('Candidate changed during byte verification')
    return spec


def verify_candidate_spec(preparation, kb_id, change_set_id, spec):
    """Reject omitted, substituted or stale input using the server's original batch."""
    if build_candidate_spec(preparation, kb_id, change_set_id) != spec:
        raise RegistryConflict('Supplied candidate differs from the complete verified batch')
