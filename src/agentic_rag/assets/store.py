"""Immutable local Source/Derived bytes, separate from Registry/Publication.

Asset references are scoped administrative storage references, not authorization
tokens. Only explicit put calls create files. Local Windows filesystem required.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Callable
from uuid import uuid4

from pydantic import ValidationError

from agentic_rag.config import ConfigurationError, checked_local_path, lstat_or_none
from agentic_rag.domain.contracts import AssetRef, ContractError, KBScopeViolation
from agentic_rag.repository.paths import relative_asset
from . import windows_io
from agentic_rag.query_timing import timed, stage, count
from agentic_rag.storage_paths import PROJECT_ROOT, DEFAULT_ROOT, LEGACY_ROOT

KINDS = {'markdown': 'markdown', 'docling_json': 'docling-json',
         'publication_manifest': 'manifest'}
LEGACY_MANIFEST_DIRECTORY = 'publication-manifest'
FaultHook = Callable[[str, Path], None]


class AssetStoreError(ContractError): pass
class AssetConflict(AssetStoreError): pass
class AssetIntegrityError(AssetStoreError): pass
class AssetPathError(AssetStoreError): pass
class AssetMissing(AssetStoreError): pass
class AssetSizeError(AssetStoreError): pass


@dataclass(frozen=True)
class VerificationResult:
    """Successful hash check at read time, NOT Registry READY/Publication state."""
    asset_ref: AssetRef
    kind: str
    size_bytes: int
    actual_sha256: str


def _identifier(value):
    # A filesystem API boundary, without changing the wider Domain ID contract.
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', value):
        raise AssetPathError('Asset Store IDs must be 1..96 ASCII letters/digits/underscore/hyphen')
    return value


def _encoded(value):
    # Lossless encoding prevents case-insensitive Windows aliases (A != a).
    return _identifier(value).encode('ascii').hex()


class AssetStore:
    def __init__(self, root: Path | None = None, *, max_asset_bytes: int = 64 * 1024 * 1024):
        self.root = DEFAULT_ROOT if root is None else Path(root)
        if not self.root.is_absolute():
            self.root = PROJECT_ROOT / self.root
        try:
            checked_local_path(PROJECT_ROOT, self.root)
            if self.root not in (DEFAULT_ROOT, LEGACY_ROOT):
                checked_local_path(PROJECT_ROOT / 'codex', self.root)
        except ConfigurationError:
            raise AssetPathError('Asset root is outside the permitted project data roots') from None
        if type(max_asset_bytes) is not int or not 1 <= max_asset_bytes <= 256 * 1024 * 1024:
            raise AssetSizeError('Asset limit must be 1..256 MiB')
        if os.name != 'nt':
            raise AssetStoreError('This Asset Store requires Windows; no unsafe rename fallback')
        self.max_asset_bytes = max_asset_bytes

    @timed('storage_path_validation_ms')
    def _safe(self, path: Path):
        from agentic_rag.registry.instance_lock import require
        require(self.root)
        try:
            checked_local_path(PROJECT_ROOT, path, self.root)
            info = lstat_or_none(path)  # not a link: every component was just checked
            if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise AssetPathError('Hard-linked assets are not accepted')
        except ConfigurationError as exc:
            raise AssetPathError(f'Unsafe asset path or link: {exc}') from exc
        return path

    def _directory(self, path):
        self._safe(path)
        path.mkdir(parents=True, exist_ok=True)
        self._safe(path)
        if not path.is_dir():
            raise AssetPathError('Expected asset directory')

    def _kb(self, kb_id):
        return 'kb_' + _encoded(kb_id)

    def _source_ref(self, kb_id, checksum):
        return AssetRef(kb_id=kb_id, asset_id='source-' + checksum, sha256=checksum,
                        storage_ref=f'{self._kb(kb_id)}/sources/sha256/{checksum[:2]}/{checksum}')

    def _derived_ref(self, kb_id, asset_id, kind, checksum, *, _legacy_manifest=False):
        if kind not in KINDS:
            raise AssetPathError('Unsupported derived kind')
        _identifier(asset_id)
        if asset_id.startswith('source-'):
            raise AssetPathError('source- is reserved for content-addressed Source IDs')
        if _legacy_manifest and kind != 'publication_manifest':
            raise AssetPathError('Legacy directory is reserved for publication manifests')
        directory = LEGACY_MANIFEST_DIRECTORY if _legacy_manifest else KINDS[kind]
        return AssetRef(kb_id=kb_id, asset_id=asset_id, sha256=checksum,
                        storage_ref=f'{self._kb(kb_id)}/derived/{directory}/{_encoded(asset_id)}')

    def _resolve(self, kb_id, ref):
        _identifier(kb_id)
        try:
            ref = AssetRef.model_validate(ref.model_dump() if isinstance(ref, AssetRef) else ref)
        except (ValidationError, ValueError, TypeError):
            raise AssetPathError('Invalid AssetRef') from None
        if ref.kb_id != kb_id:
            raise KBScopeViolation('Asset belongs to another KB')
        try:
            parts = relative_asset(ref.storage_ref).parts
        except ValueError:
            raise AssetPathError('Invalid logical storage reference') from None
        if len(parts) == 5 and parts[1:3] == ('sources', 'sha256'):
            expected, kind = self._source_ref(kb_id, ref.sha256), 'source'
        elif len(parts) == 4 and parts[1] == 'derived' and (parts[2] in KINDS.values()
                                                           or parts[2] == LEGACY_MANIFEST_DIRECTORY):
            legacy = parts[2] == LEGACY_MANIFEST_DIRECTORY
            kind = 'publication_manifest' if legacy else next(key for key, directory in KINDS.items() if directory == parts[2])
            expected = self._derived_ref(kb_id, ref.asset_id, kind, ref.sha256, _legacy_manifest=legacy)
        else:
            raise AssetPathError('Reference is not a committed Source/Derived location')
        if ref != expected:
            raise AssetPathError('Noncanonical AssetRef or KB/storage identity mismatch')
        return ref, kind, self._safe(self.root.joinpath(*parts))

    @timed('asset_read_ms','asset_read_count')
    def _read_file(self, path, *, limit):
        self._safe(path)
        try:
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise AssetPathError('Asset is not a single-link regular file')
            if before.st_size > limit:
                raise AssetSizeError('Stored asset exceeds the read limit')
            with windows_io.open_read(path) as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                    raise AssetPathError('Asset was replaced between path check and open')
                chunks, count = [], 0
                while True:
                    data = stream.read(min(65536, limit + 1 - count))
                    if not data:
                        break
                    chunks.append(data)
                    count += len(data)
                    if count > limit:
                        raise AssetSizeError('Stored asset exceeds the read limit')
                after = os.fstat(stream.fileno())
                current = self._safe(path).lstat()
                if ((current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                        or after.st_size != count or opened.st_size != count
                        or after.st_mtime_ns != opened.st_mtime_ns):
                    raise AssetIntegrityError('Asset changed while being read')
                return b''.join(chunks)
        except FileNotFoundError as exc:
            # Ordinary Windows lstat may report PATH_NOT_FOUND for an existing
            # long path; never classify this ambiguous case as a missing asset.
            if getattr(exc, 'winerror', None) in (3, 206) and len(str(path)) >= 260:
                raise AssetPathError('Windows long asset path cannot be reliably checked') from exc
            raise AssetMissing('Asset file is missing') from None
        except windows_io.UnsafeHandle:
            raise AssetPathError('Unsafe asset file handle') from None
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 206 and len(str(path)) >= 260:
                raise AssetPathError('Windows long asset path cannot be reliably checked') from exc
            raise AssetStoreError('Asset could not be read safely') from None

    def _stage(self, kb_id, data, fault, *, limit):
        if type(data) is not bytes:
            raise TypeError('Asset input must be immutable bytes')
        if len(data) > limit:
            raise AssetSizeError('Asset input exceeds the write limit')
        work = self.root / self._kb(kb_id) / 'work' / 'asset-store'
        self._directory(work)
        temporary = self._safe(work / (uuid4().hex + '.part'))
        if fault:
            fault('before_stage', temporary)
        digest = hashlib.sha256()
        # Exclusive create. Faulted files remain in this controlled Work area;
        # no automatic GC or deletion of another job's paths is attempted.
        with temporary.open('xb') as stream:
            for offset in range(0, len(data), 65536):
                chunk = data[offset:offset + 65536]
                stream.write(chunk)
                digest.update(chunk)
                if fault and offset == 0:
                    fault('mid_write', temporary)
            stream.flush()
            os.fsync(stream.fileno())
        staged = self._read_file(temporary, limit=limit)
        checksum = digest.hexdigest()
        if len(staged) != len(data) or hashlib.sha256(staged).hexdigest() != checksum:
            raise AssetIntegrityError('Staging bytes do not match the completed write')
        return temporary, checksum

    def _install(self, staged, target, expected, *, limit):
        self._directory(target.parent)
        self._safe(staged)
        self._safe(target)
        if staged.stat().st_dev != target.parent.stat().st_dev:
            raise AssetPathError('Staging and target must be on the same volume')
        def reuse_existing():
            existing = self._read_file(target, limit=limit)
            if hashlib.sha256(existing).hexdigest() != expected:
                raise AssetConflict('Existing immutable target has different content')
            # Only remove this successful operation's unique staging file.
            self._safe(staged).unlink()

        if target.exists():
            reuse_existing()
        else:
            try:
                windows_io.move_noreplace(staged, target)
            except FileExistsError:
                reuse_existing()
            except OSError as exc:
                # A concurrent reader may make Windows report sharing/access
                # denial rather than FILE_EXISTS. Reuse only a fully checked
                # existing target; never retry with replace or delete.
                if getattr(exc, 'winerror', None) in (5, 32) and target.exists():
                    reuse_existing()
                else:
                    raise AssetStoreError('No-clobber publication failed') from None
        actual = self._read_file(target, limit=limit)
        if hashlib.sha256(actual).hexdigest() != expected:
            raise AssetIntegrityError('Committed asset checksum mismatch')

    def _claim_bytes(self, ref, kind):
        return json.dumps(dict(kb_id=ref.kb_id, asset_id=ref.asset_id, kind=kind, sha256=ref.sha256),
                          sort_keys=True, separators=(',', ':')).encode()

    def _claim_path(self, ref):
        return self._safe(self.root / self._kb(ref.kb_id) / 'derived' / '_claims' / (_encoded(ref.asset_id) + '.json'))

    def wrote_unregistered(self, kb_id: str, storage_ref: str, data: bytes) -> bool:
        """Whether this store wrote the file for this KB, without needing a Registry row.

        A write can finish and its registration still fail or be interrupted. A
        source proves itself by its content address; derived files and claims
        prove themselves by the identity claim that is written before them.
        """
        checksum = hashlib.sha256(data).hexdigest()
        if storage_ref == self._source_ref(kb_id, checksum).storage_ref:
            return True
        parts = storage_ref.split('/')
        if len(parts) != 4 or parts[:2] != [self._kb(kb_id), 'derived']:
            return False
        is_claim = parts[2] == '_claims'
        try:
            claim = data if is_claim else self._read_file(
                self.root / parts[0] / 'derived' / '_claims' / (parts[3] + '.json'), limit=2048)
            row = json.loads(claim)
            refs = [self._derived_ref(kb_id, row['asset_id'], row['kind'], row['sha256'])]
            if row['kind'] == 'publication_manifest':
                refs.append(self._derived_ref(kb_id, row['asset_id'], row['kind'], row['sha256'], _legacy_manifest=True))
            if claim != self._claim_bytes(refs[0], row['kind']):
                return False
            if is_claim:
                return self._claim_path(refs[0]) == self.root / storage_ref
        except (ContractError, OSError, ValueError, TypeError, KeyError):
            return False
        return checksum == refs[0].sha256 and storage_ref in [ref.storage_ref for ref in refs]

    def put_source(self, kb_id: str, data: bytes, *, _fault: FaultHook | None = None) -> AssetRef:
        _identifier(kb_id)
        staged, checksum = self._stage(kb_id, data, _fault, limit=self.max_asset_bytes)
        ref = self._source_ref(kb_id, checksum)
        _, _, target = self._resolve(kb_id, ref)
        if _fault:
            _fault('before_publish', target)
        self._install(staged, target, checksum, limit=self.max_asset_bytes)
        self.read_asset(kb_id, ref)
        if _fault:
            _fault('after_publish', target)
        return ref

    def put_derived(self, kb_id: str, asset_id: str, kind: str, data: bytes,
                    *, _fault: FaultHook | None = None) -> AssetRef:
        # Validate identity/kind before creating staging or data directories.
        self._derived_ref(kb_id, asset_id, kind, '0' * 64)
        staged, checksum = self._stage(kb_id, data, _fault, limit=self.max_asset_bytes)
        ref = self._derived_ref(kb_id, asset_id, kind, checksum)
        if kind == 'publication_manifest':
            legacy = self._derived_ref(kb_id, asset_id, kind, checksum, _legacy_manifest=True)
            legacy_path = self._resolve(kb_id, legacy)[2]
            new_path = self._resolve(kb_id, ref)[2]
            if legacy_path.exists():
                if new_path.exists():
                    raise AssetConflict('Manifest identity exists in both legacy and current directories')
                ref = legacy
        _, _, target = self._resolve(kb_id, ref)
        if _fault:
            _fault('before_publish', target)
        # One immutable identity claim across ALL derived kinds prevents two
        # concurrent writers from assigning the same Asset ID to different kinds.
        # A claim alone is not a committed/readable asset. Same-request retry can
        # complete a claim left behind by a failure before payload publication.
        claim = self._claim_bytes(ref, kind)
        claim_stage, claim_hash = self._stage(kb_id, claim, None, limit=2048)
        self._install(claim_stage, self._claim_path(ref), claim_hash, limit=2048)
        if _fault:
            _fault('after_claim', target)
        self._install(staged, target, checksum, limit=self.max_asset_bytes)
        self.read_asset(kb_id, ref)
        if _fault:
            _fault('after_publish', target)
        return ref

    @timed('asset_validation_ms')
    def read_asset(self, kb_id: str, asset_ref: AssetRef) -> bytes:
        return self.read_asset_with_kind(kb_id, asset_ref)[0]

    @timed('asset_validation_ms')
    def read_asset_with_kind(self, kb_id: str, asset_ref: AssetRef) -> tuple[bytes, str]:
        """Return bytes and canonical kind from one checked read, never a cached permit."""
        ref, kind, path = self._resolve(kb_id, asset_ref)
        if kind != 'source':
            if self._read_file(self._claim_path(ref), limit=2048) != self._claim_bytes(ref, kind):
                raise AssetIntegrityError('Derived identity claim does not match the AssetRef')
        data = self._read_file(path, limit=self.max_asset_bytes)
        count('asset_read_bytes',len(data))
        with stage('asset_hash_ms'):
            checksum=hashlib.sha256(data).hexdigest()
        if checksum != ref.sha256:
            raise AssetIntegrityError('Asset bytes do not match the referenced SHA-256')
        return data, kind

    def verify_asset(self, kb_id: str, asset_ref: AssetRef) -> VerificationResult:
        ref = AssetRef.model_validate(asset_ref.model_dump() if isinstance(asset_ref, AssetRef) else asset_ref)
        data, kind = self.read_asset_with_kind(kb_id, ref)
        # read_asset_with_kind has already checked this digest over these bytes.
        return VerificationResult(ref, kind, len(data), ref.sha256)
