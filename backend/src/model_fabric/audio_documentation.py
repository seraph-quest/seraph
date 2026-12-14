"""Historical audio documentation staging: settled-cleanup only.

The OpenRouter metadata producer that staged these rows and its operator
review were retired (#1179 removed their API; #1484 removed the code). What
remains is the startup reconciliation that releases settled private staging
left by an older install, the bounded storage shapes it authenticates, and
the closed metadata-selection models the settings API still refuses and reads
back.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import stat
from typing import Literal, Annotated

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text, update
from sqlmodel import select
from config.settings import settings
from src.db.models import (OperatorSession, ModelAudioDocumentationAttestationRecord as Bundle,
    ModelAudioDocumentationSourceRecord as Source)
from src.workspace.state_registry import canonical_workspace_root

SHA = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
CATALOG = 'openrouter-audio-guide.v1'
RESERVED_BYTES = 16384 + 2 * 262144
# Fixed storage shapes for this documentary producer only. Partial acquisition
# and rejected readback are bounded too; they never become cleanup authority.
# Byte lengths use length(CAST(x AS BLOB)), not octet_length: the backend
# image ships SQLite 3.40.1 and octet_length only arrived in 3.43.
BUNDLE_STORAGE = ("typeof(id)='text' AND length(CAST(id AS BLOB))=32 "
    "AND typeof(revision)='integer' AND revision BETWEEN 0 AND 2 "
    "AND typeof(reserved_bytes)='integer' AND reserved_bytes IN (0,540672) "
    "AND typeof(owner_principal_id)='text' AND length(CAST(owner_principal_id AS BLOB)) BETWEEN 1 AND 128 "
    "AND typeof(original_root_id)='text' AND length(CAST(original_root_id AS BLOB)) BETWEEN 1 AND 128 "
    "AND typeof(profile_hash)='text' AND length(CAST(profile_hash AS BLOB))=64 "
    "AND typeof(state)='text' AND state IN ('staged','deleting','rejected','accepted') "
    "AND typeof(binding_json)='text' AND length(CAST(binding_json AS BLOB)) BETWEEN 1 AND 16384 "
    "AND typeof(bundle_digest)='text' AND length(CAST(bundle_digest AS BLOB))=64 "
    "AND (error_code IS NULL OR (typeof(error_code)='text' AND length(CAST(error_code AS BLOB)) BETWEEN 1 AND 64)) "
    "AND typeof(created_at)='text' AND length(CAST(created_at AS BLOB)) BETWEEN 1 AND 32 "
    "AND typeof(expires_at)='text' AND length(CAST(expires_at AS BLOB)) BETWEEN 1 AND 32 "
    "AND ((revision=0 AND state='staged' AND reserved_bytes=540672 AND (error_code IS NULL OR error_code='audio_documentation_acquisition_incomplete')) "
    "OR (revision=1 AND state IN ('staged','deleting') AND reserved_bytes=540672 AND error_code='audio_documentation_source_incomplete') "
    "OR (revision=2 AND state='rejected' AND reserved_bytes=0 AND error_code='audio_documentation_source_incomplete'))")
SOURCE_STORAGE = ("typeof(id)='text' AND length(CAST(id AS BLOB))=32 "
    "AND typeof(attestation_id)='text' AND length(CAST(attestation_id AS BLOB))=32 "
    "AND typeof(source_id)='text' AND length(CAST(source_id AS BLOB)) BETWEEN 1 AND 15 "
    "AND typeof(source_url)='text' AND length(CAST(source_url AS BLOB)) BETWEEN 1 AND 320 "
    "AND typeof(object_id)='text' AND length(CAST(object_id AS BLOB))=39 "
    "AND typeof(sha256)='text' AND length(CAST(sha256 AS BLOB))=64 "
    "AND typeof(acquired_at)='text' AND length(CAST(acquired_at AS BLOB)) BETWEEN 1 AND 32 "
    "AND typeof(ordinal)='integer' AND ordinal IN (0,1) "
    "AND typeof(size_bytes)='integer' AND size_bytes BETWEEN 1 AND 262144")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class DocumentationError(ValueError):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


class Closed(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)


class SelectMetadataCredential(Closed):
    action: Literal['select_existing_management_credential']
    vault_key_name: str = Field(min_length=1, max_length=128)
    expected_audio_profile_hash: SHA
    operation_scope: Literal['selected_audio_profile_metadata']


class DisableMetadataCredential(Closed):
    action: Literal['disable']


MetadataSelection = Annotated[SelectMetadataCredential | DisableMetadataCredential, Field(discriminator='action')]


class AudioMetadataAccessV1(Closed):
    schema_version: Literal['audio-metadata-access.v1']
    selection_id: str
    owner_principal_id: str
    original_root_id: str
    profile_hash: SHA
    egress_revision: int = Field(ge=1)
    vault_key_name: str = Field(min_length=1, max_length=128)
    vault_binding_digest: SHA
    vault_identity: dict
    credential_class: Literal['openrouter_management']
    operation_scope: Literal['selected_audio_profile_metadata']
    configured_at: str
    expires_at: str


def access_readback(access):
    if access is None:
        return None
    access = AudioMetadataAccessV1.model_validate(access)
    return {'selection_ref': access.selection_id, 'selection_digest': digest(access.model_dump()),
        'profile_hash': access.profile_hash, 'expires_at': access.expires_at,
        'operation_scope': access.operation_scope, 'credential_class': access.credential_class,
        'management_scope': 'account_level_unscoped_administration', 'availability': 'unverified'}


def object_directory():
    root = canonical_workspace_root(settings.workspace_dir)
    fd = os.open(root, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for name in ('.model-fabric', 'audio-documentation', 'objects'):
            try: os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError: pass
            child = os.open(name, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW, dir_fd=fd)
            facts=os.fstat(child)
            if facts.st_uid!=os.getuid() or stat.S_IMODE(facts.st_mode)!=0o700:
                os.close(child)
                raise DocumentationError('audio_documentation_private_directory_invalid')
            os.close(fd); fd=child
        return fd
    except BaseException:
        os.close(fd); raise


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate metadata field')
            result[key] = value
        return result
    def nonfinite(value):
        raise ValueError('nonfinite metadata number')
    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=nonfinite)
    except (ValueError, UnicodeError, RecursionError):
        raise DocumentationError('audio_metadata_json_invalid') from None


def successful_inventory(row, sources):
    """Authenticate the exact producer-issued physical inventory, never infer it."""
    if (row.revision != 1 or row.error_code != 'audio_documentation_source_incomplete'
        or row.reserved_bytes != RESERVED_BYTES or row.state not in {'staged','deleting'}
        or len(row.binding_json.encode()) > 16384):
        raise DocumentationError('audio_documentation_cleanup_unknown')
    binding = strict_json(row.binding_json)
    keys = {'inventory_schema','selection_digest','model','endpoint_tag',
        'configuration_revision','catalog_id','sources'}
    if (not isinstance(binding,dict) or set(binding)!=keys
        or binding['inventory_schema']!='audio-documentary-inventory.v1'
        or canonical(binding)!=row.binding_json or digest(binding)!=row.bundle_digest
        or binding['catalog_id']!=CATALOG
        or not isinstance(binding['model'],str)
        or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',binding['model'])
        or not isinstance(binding['selection_digest'],str)
        or not re.fullmatch(r'[0-9a-f]{64}',binding['selection_digest'])
        or not isinstance(binding['endpoint_tag'],str) or not 1<=len(binding['endpoint_tag'])<=256
        or type(binding['configuration_revision']) is not int or binding['configuration_revision']<1
        or not isinstance(binding['sources'],list) or len(binding['sources'])!=2 or len(sources)!=2):
        raise DocumentationError('audio_documentation_cleanup_unknown')
    expected = [('key-type','https://openrouter.ai/api/v1/key',16384),
        ('model-endpoints','https://openrouter.ai/api/v1/models/'+binding['model']+'/endpoints',262144)]
    for ordinal,(source,entry,(identifier,url,maximum)) in enumerate(zip(sources,binding['sources'],expected)):
        facts={'ordinal':source.ordinal,'source_row_id':source.id,'source_id':source.source_id,
            'source_url':source.source_url,'object_id':source.object_id,'sha256':source.sha256,
            'size_bytes':source.size_bytes}
        if (not isinstance(entry,dict) or entry!=facts or set(entry)!=set(facts)
            or type(entry['ordinal']) is not int or entry['ordinal']!=ordinal
            or type(entry['size_bytes']) is not int or not 1<=entry['size_bytes']<=maximum
            or source.attestation_id!=row.id or source.source_id!=identifier or source.source_url!=url
            or not re.fullmatch(r'[0-9a-f]{32}\.source',source.object_id)
            or not re.fullmatch(r'[0-9a-f]{64}',source.sha256)):
            raise DocumentationError('audio_documentation_cleanup_unknown')
    if sources[0].id==sources[1].id or sources[0].object_id==sources[1].object_id:
        raise DocumentationError('audio_documentation_cleanup_unknown')


async def source_storage_count(db, identifier, *, partial=False):
    count,valid=(await db.execute(text("SELECT count(*), sum(CASE WHEN "+SOURCE_STORAGE+
        " THEN 1 ELSE 0 END) FROM model_audio_documentation_sources WHERE attestation_id=:id"),
        {'id':identifier})).one()
    if not (0<=count<=2 if partial else count==2) or (valid or 0)!=count:
        raise DocumentationError('audio_documentation_cleanup_unknown')


async def bounded_bundle(db, identifier, *, settled_only=False):
    condition=BUNDLE_STORAGE
    if settled_only:
        condition+=" AND revision=1 AND reserved_bytes=540672 AND state IN ('staged','deleting') AND error_code='audio_documentation_source_incomplete'"
    revision=(await db.execute(select(Bundle.revision).where(Bundle.id==identifier,text(condition)))).scalar_one_or_none()
    if revision is None:raise DocumentationError('audio_documentation_cleanup_unknown')
    await source_storage_count(db,identifier,partial=revision==0)
    # Repeat the predicate on the actual body SELECT: preflight must not be a
    # byte-bound TOCTOU if another writer changes storage between these reads.
    try:
        row=(await db.execute(select(Bundle).where(Bundle.id==identifier,text(condition))
            .execution_options(populate_existing=True))).scalar_one_or_none()
        if row is None:raise DocumentationError('audio_documentation_cleanup_unknown')
        return row
    except (ValueError,TypeError):raise DocumentationError('audio_documentation_cleanup_unknown') from None


async def cleanup_witness(db, identifier):
    row=await bounded_bundle(db,identifier,settled_only=True)
    try:
        sources=(await db.execute(select(Source).where(Source.attestation_id==identifier,text(SOURCE_STORAGE))
            .order_by(Source.ordinal).limit(4))).scalars().all()
    except (ValueError,TypeError):raise DocumentationError('audio_documentation_cleanup_unknown') from None
    successful_inventory(row,sources)
    return row,sources


def same_witness(row, state):
    return (Bundle.id==row.id,Bundle.revision==1,Bundle.state==state,
        Bundle.error_code=='audio_documentation_source_incomplete',Bundle.reserved_bytes==RESERVED_BYTES,
        Bundle.owner_principal_id==row.owner_principal_id,Bundle.original_root_id==row.original_root_id,
        Bundle.profile_hash==row.profile_hash,Bundle.binding_json==row.binding_json,
        Bundle.bundle_digest==row.bundle_digest,Bundle.expires_at==row.expires_at)


async def expired_owner(db,row):
    root=await db.get(OperatorSession,row.original_root_id)
    if root is not None and root.principal_id!=row.owner_principal_id:
        raise DocumentationError('audio_documentation_cleanup_unknown')
    now=datetime.now(timezone.utc)
    return (utc(row.expires_at)<=now or root is None or root.revoked_at is not None
        or utc(root.idle_expires_at)<=now or utc(root.absolute_expires_at)<=now)


def remove_original_sources(sources):
    parent=object_directory()
    try:
        for source in sources:
            try:
                fd=os.open(source.object_id,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=parent)
            except FileNotFoundError: continue
            try:
                facts=os.fstat(fd)
                if (not stat.S_ISREG(facts.st_mode) or facts.st_nlink!=1 or facts.st_uid!=os.getuid()
                    or stat.S_IMODE(facts.st_mode)!=0o600 or facts.st_size!=source.size_bytes):
                    raise DocumentationError('audio_documentation_cleanup_unknown')
                hashed=hashlib.sha256();remaining=source.size_bytes
                while remaining:
                    chunk=os.read(fd,min(16384,remaining))
                    if not chunk: raise DocumentationError('audio_documentation_cleanup_unknown')
                    remaining-=len(chunk);hashed.update(chunk)
                if os.read(fd,1) or hashed.hexdigest()!=source.sha256:
                    raise DocumentationError('audio_documentation_cleanup_unknown')
                try:
                    current=os.stat(source.object_id,dir_fd=parent,follow_symlinks=False)
                    if (current.st_dev,current.st_ino)!=(facts.st_dev,facts.st_ino):
                        raise DocumentationError('audio_documentation_cleanup_unknown')
                    os.unlink(source.object_id,dir_fd=parent)
                except FileNotFoundError: pass
            finally: os.close(fd)
        os.fsync(parent)
    finally: os.close(parent)


async def delete_successful(repository, original, *, automatic):
    """Same-witness deletion; only the exact final CAS winner releases quota."""
    try:
        async with repository._session() as db:
            await db.execute(text('BEGIN IMMEDIATE'))
            row,sources=await cleanup_witness(db,original.id)
            if any(getattr(row,key)!=getattr(original,key) for key in
                ('revision','state','bundle_digest','binding_json','owner_principal_id','original_root_id')):
                return False
            if automatic:
                eligible=await expired_owner(db,row)
                if row.state=='staged' and not eligible: return False
            if row.state=='staged':
                changed=await db.execute(update(Bundle).where(*same_witness(row,'staged')).values(state='deleting'))
                if changed.rowcount!=1: return False
        remove_original_sources(sources)
        async with repository._session() as db:
            await db.execute(text('BEGIN IMMEDIATE'))
            current,current_sources=await cleanup_witness(db,row.id)
            if current.binding_json!=row.binding_json or current.bundle_digest!=row.bundle_digest: return False
            changed=await db.execute(update(Bundle).where(*same_witness(row,'deleting')).values(
                state='rejected',reserved_bytes=0,revision=2))
            return changed.rowcount==1
    except (DocumentationError,OSError,ValueError):
        return False


async def cleanup_settled(repository):
    counts={'inspected':0,'deleted':0,'unknown':0}
    async with repository._session() as db:
        # Corrupt headers count as unknown without returning their raw bytes.
        # The fixed CASE projections precede even cleanup_witness's preflight.
        rows=(await db.execute(text("SELECT "
            "CASE WHEN typeof(id)='text' AND length(CAST(id AS BLOB))=32 THEN id END, "
            "CASE WHEN typeof(revision)='integer' THEN revision END, "
            "CASE WHEN typeof(state)='text' AND length(CAST(state AS BLOB)) BETWEEN 1 AND 8 THEN state END, "
            "CASE WHEN typeof(error_code)='text' AND length(CAST(error_code AS BLOB)) BETWEEN 1 AND 38 THEN error_code END "
            "FROM model_audio_documentation_attestations WHERE reserved_bytes>0 LIMIT 17"))).all()
    if len(rows)>16: return {'inspected':17,'deleted':0,'unknown':17}
    for identifier,revision,state,error in rows:
        counts['inspected']+=1
        if identifier is None or revision!=1 or state not in {'staged','deleting'} or error!='audio_documentation_source_incomplete':
            counts['unknown']+=1;continue
        try:
            async with repository._session() as db:
                row,_=await cleanup_witness(db,identifier)
                if row.state=='staged' and not await expired_owner(db,row): continue
            if await delete_successful(repository,row,automatic=True): counts['deleted']+=1
            else: counts['unknown']+=1
        except (DocumentationError,OSError,ValueError): counts['unknown']+=1
    return counts








