"""Publication metadata in the same Registry, with caller-owned transactions."""
from agentic_rag.domain.contracts import IndexDefinition, IndexGeneration, KBHead
from .repositories import CoreRepositories, RegistryConflict, _validated


class PublicationRepositories(CoreRepositories):
    _TABLES = CoreRepositories._TABLES | frozenset({
        'publication_environment', 'index_definitions', 'index_generations', 'publications',
        'publication_entries', 'publication_derived_assets', 'publication_units',
        'publication_validations', 'kb_heads', 'activation_operations',
    })

    def create_index_definition(self, value):
        value = _validated(IndexDefinition, value)
        self._insert('index_definitions', dict(kb_id=value.kb_id,
            index_definition_id=value.index_definition_id), value.model_dump())
        return self.get_index_definition(value.kb_id, value.index_definition_id)

    def get_index_definition(self, kb_id, index_definition_id):
        return IndexDefinition(**dict(self._get('index_definitions', dict(
            kb_id=kb_id, index_definition_id=index_definition_id))))

    def create_index_generation(self, value):
        value = _validated(IndexGeneration, value)
        self._insert('index_generations', dict(kb_id=value.kb_id,
            generation_id=value.generation_id), value.model_dump())
        return self.get_index_generation(value.kb_id, value.generation_id)

    def get_index_generation(self, kb_id, generation_id):
        return IndexGeneration(**dict(self._get('index_generations', dict(
            kb_id=kb_id, generation_id=generation_id))))

    def get_head(self, kb_id):
        return KBHead(**dict(self._get('kb_heads', dict(kb_id=kb_id))))

    def candidate(self, kb_id, publication_id):
        return self._get('publications', dict(kb_id=kb_id, publication_id=publication_id))

    def evidence(self, kb_id, publication_id):
        return self._find('publication_validations', dict(kb_id=kb_id, publication_id=publication_id))

    def store_candidate(self, manifest, ref):
        m = manifest
        identity = dict(kb_id=m.kb_id, publication_id=m.publication_id)
        self.register_asset(ref)
        self._insert('publications', identity, dict(**identity,
            generation_id=m.generation.generation_id, base_publication_id=m.base_publication_id,
            base_revision=m.base_revision, manifest_asset_id=ref.asset_id, manifest_sha256=ref.sha256))
        for table, rows in self.selection_rows(m).items():
            for row in rows:
                if table == 'publication_units':
                    key = {k: v for k, v in row.items() if k != 'content_asset_id'}
                else:
                    key = row
                self._insert(table, key, row)
        self.check_selection(m)

    @staticmethod
    def selection_rows(m):
        rows = {t: [] for t in ('publication_entries', 'publication_derived_assets', 'publication_units')}
        for e in m.entries:
            v = e.version.ref
            base = dict(kb_id=m.kb_id, publication_id=m.publication_id, document_id=v.document_id,
                        version_id=v.version_id, revision_id=e.revision.revision_id)
            rows['publication_entries'].append(dict(**base, source_asset_id=e.version.source_asset.asset_id))
            rows['publication_derived_assets'].extend(dict(**base, asset_id=a.ref.asset_id) for a in e.derived_assets)
            rows['publication_units'].extend(dict(**base, unit_id=u.ref.unit_id,
                content_asset_id=u.ref.content_asset.asset_id) for u in e.units)
        return rows

    def check_selection(self, manifest):
        for table, expected in self.selection_rows(manifest).items():
            actual = self._db.execute(f'SELECT * FROM {table} WHERE kb_id=? AND publication_id=?',
                                     (manifest.kb_id, manifest.publication_id)).fetchall()
            # Sets compare full composite identities AND asset refs, not counts.
            encode = lambda row: tuple(sorted(dict(row).items()))
            if {encode(row) for row in actual} != {encode(row) for row in expected}:
                raise RegistryConflict('Stored Publication selection differs from Manifest')

    @staticmethod
    def result(row):
        from agentic_rag.domain.contracts import ActivationResult
        return ActivationResult(status=row['result_status'], head=KBHead(kb_id=row['kb_id'],
            active_publication_id=row['resulting_publication_id'], revision=row['resulting_revision']))

    def operation(self, operation_id):
        return self._find('activation_operations', dict(operation_id=operation_id))
