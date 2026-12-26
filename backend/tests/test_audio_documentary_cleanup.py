"""Startup cleanup of historical audio documentation staging.

The OpenRouter producer that wrote these rows is gone (#1179 removed its API,
#1484 its code). Each test writes the historical rows and private objects
directly, in the exact shapes and order the producer's ``stage`` wrote them on
develop (charged revision-0 header, then each Source row before its private
0600 object, then the revision-1 inventory CAS), so the real cleanup runs
against real historical data. Process races only schedule existing code.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import update, text, event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from src.db.engine import create_database_engine
from sqlmodel import select

from config.settings import settings
from src.auth.service import create_session
from src.db.models import OperatorSession
from src.db.models import ModelAudioDocumentationAttestationRecord as Bundle, ModelAudioDocumentationSourceRecord as Source
from src.model_fabric import audio_documentation as doc
from src.model_fabric.repository import ModelFabricRepository
from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
from tests.support.sqlite_floor import shadow_functions_newer_than_floor

# The two fixed official metadata reads the producer acquired, with the exact
# bytes its scripted test transport answered on develop.
HISTORICAL_SOURCES = (
    ('key-type','https://openrouter.ai/api/v1/key',json.dumps({'data':{'is_management_key':True}}).encode()),
    ('model-endpoints','https://openrouter.ai/api/v1/models/vendor/audio/endpoints',
        json.dumps({'data':{'id':'vendor/audio','endpoints':[{'tag':'deepinfra/turbo'}]}}).encode()),
)


@pytest.fixture
async def historical(async_db,tmp_path,monkeypatch):
    root=tmp_path/'workspace';root.mkdir()
    monkeypatch.setattr(settings,'workspace_dir',str(root))
    monkeypatch.setenv('SERAPH_WORKSPACE_LIFECYCLE_PATH',str(tmp_path/'lifecycle'))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=root))
    monkeypatch.setattr(settings,'operator_auth_secret','offline-documentary-root')
    _token,operator=await create_session()
    return ModelFabricRepository(),operator


def write_historical_object(object_id, raw):
    """The producer's private publication: one new 0600 file, fsynced, in the 0700 object directory."""
    parent=doc.object_directory()
    try:
        fd=os.open(object_id,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=parent)
        try:
            view=memoryview(raw)
            while view: view=view[os.write(fd,view):]
            os.fsync(fd)
        finally: os.close(fd)
        os.fsync(parent)
    finally: os.close(parent)


async def write_historical_staging(historical, async_db, *, settled=True):
    """Write one owner's staging exactly as the retired producer left it.

    ``settled`` is a successful acquisition (revision 1, two sources, the
    authenticated inventory). Otherwise the acquisition was cancelled after its
    first source: the header keeps revision 0 with the producer's
    ``audio_documentation_acquisition_incomplete`` marker and an empty inventory.
    """
    _,operator=historical
    binding={'inventory_schema':'audio-documentary-inventory.v1','selection_digest':doc.digest({'selection':'historical'}),
        'model':'vendor/audio','endpoint_tag':'deepinfra/turbo','configuration_revision':2,
        'catalog_id':doc.CATALOG,'sources':[]}
    row_id=uuid4().hex
    async with async_db() as db:
        db.add(Bundle(id=row_id,owner_principal_id=operator.principal.principal_id,original_root_id=operator.session_id,
            profile_hash=doc.digest({'profile':'openrouter.audio'}),binding_json=doc.canonical(binding),
            bundle_digest=doc.digest(binding),expires_at=datetime.now(timezone.utc)+timedelta(minutes=10)))
    for ordinal,(source_id,url,raw) in enumerate(HISTORICAL_SOURCES[:2 if settled else 1]):
        facts={'id':uuid4().hex,'attestation_id':row_id,'ordinal':ordinal,'source_id':source_id,'source_url':url,
            'object_id':uuid4().hex+'.source','sha256':hashlib.sha256(raw).hexdigest(),'size_bytes':len(raw)}
        async with async_db() as db: db.add(Source(**facts))
        write_historical_object(facts['object_id'],raw)
        binding['sources'].append({'ordinal':ordinal,'source_row_id':facts['id'],'source_id':source_id,
            'source_url':url,'object_id':facts['object_id'],'sha256':facts['sha256'],'size_bytes':len(raw)})
    async with async_db() as db:
        if settled:
            changed=await db.execute(update(Bundle).where(Bundle.id==row_id,Bundle.revision==0,Bundle.state=='staged',
                Bundle.error_code.is_(None)).values(binding_json=doc.canonical(binding),bundle_digest=doc.digest(binding),
                error_code='audio_documentation_source_incomplete',revision=1))
        else:
            changed=await db.execute(update(Bundle).where(Bundle.id==row_id,Bundle.revision==0,Bundle.state=='staged',
                Bundle.error_code.is_(None)).values(error_code='audio_documentation_acquisition_incomplete'))
        assert changed.rowcount==1
    async with async_db() as db:
        row=await db.get(Bundle,row_id)
        sources=(await db.execute(select(Source).where(Source.attestation_id==row_id).order_by(Source.ordinal))).scalars().all()
    return row,sources


async def settled(historical, async_db):
    repository,operator=historical
    row,sources=await write_historical_staging(historical,async_db)
    return repository,operator,row,sources


@pytest.mark.parametrize('async_db',['file'],indirect=True)
async def test_cancelled_unsettled_acquisition_remains_charged(historical,async_db):
    repository,_=historical
    row,sources=await write_historical_staging(historical,async_db,settled=False)
    assert row.revision==0 and row.error_code=='audio_documentation_acquisition_incomplete'
    assert (await repository.cleanup_settled_audio_documentation())=={'inspected':1,'deleted':0,'unknown':1}
    # The operator's manual reject ran the same non-automatic deletion; it refuses too.
    assert await doc.delete_successful(repository,row,automatic=False) is False
    async with async_db() as db: assert (await db.get(Bundle,row.id)).reserved_bytes==doc.RESERVED_BYTES
    [source]=sources
    raw=(Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'/source.object_id).read_bytes()
    assert len(raw)==source.size_bytes and hashlib.sha256(raw).hexdigest()==source.sha256


@pytest.mark.parametrize('async_db',['file'],indirect=True)
@pytest.mark.parametrize('reason',['expiry','revoked','active'])
async def test_autonomous_settled_cleanup(historical,async_db,reason):
    repository,operator,row,sources=await settled(historical,async_db)
    async with async_db() as db:
        if reason=='expiry': await db.execute(update(Bundle).where(Bundle.id==row.id).values(expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)))
        if reason=='revoked': await db.execute(update(OperatorSession).where(OperatorSession.id==operator.session_id).values(revoked_at=datetime.now(timezone.utc)))
    result=await repository.cleanup_settled_audio_documentation()
    assert result=={'inspected':1,'deleted':int(reason!='active'),'unknown':0}
    async with async_db() as db: current=await db.get(Bundle,row.id)
    assert current.reserved_bytes==(doc.RESERVED_BYTES if reason=='active' else 0)
    assert all((Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'/s.object_id).exists()==(reason=='active') for s in sources)


@pytest.mark.parametrize('async_db',['file'],indirect=True)
@pytest.mark.parametrize('fault',['missing','extra','substituted','legacy','digest','reordered','mode','symlink','hash','failed-deleting','accepted','inflight'])
async def test_invalid_inventory_or_physical_state_stays_charged(historical,async_db,fault):
    repository,_,row,sources=await settled(historical,async_db)
    objects=Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'
    async with async_db() as db:
        current=await db.get(Bundle,row.id);current.expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)
        if fault=='missing': await db.delete(await db.get(Source,sources[0].id))
        if fault=='extra': db.add(Source(attestation_id=row.id,ordinal=2,source_id='extra',source_url='https://openrouter.ai',object_id='f'*32+'.source',sha256='a'*64,size_bytes=1))
        if fault=='substituted':
            source=await db.get(Source,sources[0].id);source.object_id='f'*32+'.source';db.add(source)
        if fault=='legacy':
            binding=json.loads(current.binding_json);del binding['inventory_schema'];current.binding_json=doc.canonical(binding);current.bundle_digest=doc.digest(binding)
        if fault=='digest': current.bundle_digest='a'*64
        if fault=='reordered':
            binding=json.loads(current.binding_json);binding['sources'].reverse();current.binding_json=doc.canonical(binding);current.bundle_digest=doc.digest(binding)
        if fault=='failed-deleting': current.state='deleting';current.error_code='audio_documentation_acquisition_incomplete'
        if fault=='accepted': current.state='accepted'
        if fault=='inflight': current.revision=0;current.error_code=None
        db.add(current)
    target=objects/sources[0].object_id
    if fault=='mode': target.chmod(0o644)
    if fault=='symlink': target.unlink();target.symlink_to(objects/sources[1].object_id)
    if fault=='hash': target.write_bytes(b'x'*sources[0].size_bytes)
    result=await repository.cleanup_settled_audio_documentation()
    assert result=={'inspected':1,'deleted':0,'unknown':1}
    async with async_db() as db: assert (await db.get(Bundle,row.id)).reserved_bytes==doc.RESERVED_BYTES
    assert (objects/sources[1].object_id).exists()


@pytest.mark.parametrize('async_db',['file'],indirect=True)
async def test_deleting_positive_absence_resumes(historical,async_db):
    repository,_,row,sources=await settled(historical,async_db)
    async with async_db() as db: await db.execute(update(Bundle).where(Bundle.id==row.id).values(state='deleting'))
    (Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'/sources[0].object_id).unlink()
    assert (await repository.cleanup_settled_audio_documentation())['deleted']==1


@pytest.mark.parametrize('async_db',['file'],indirect=True)
@pytest.mark.parametrize('column',['id','attestation_id','ordinal','source_id','source_url','object_id','sha256','size_bytes','acquired_at'])
@pytest.mark.parametrize('fault',['oversize','blob'])
async def test_source_corruption_denied_before_orm_materialization(historical,async_db,monkeypatch,column,fault):
    repository,_,row,sources=await settled(historical,async_db)
    objects=Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'
    before={s.object_id:(objects/s.object_id).read_bytes() for s in sources}
    async with async_db() as db:
        if column=='attestation_id':
            # Simulate already-corrupt disk storage, then restore enforcement
            # before exercising the real reader. Normal writers cannot do this.
            await db.execute(text('PRAGMA foreign_keys=OFF'))
        await db.execute(update(Bundle).where(Bundle.id==row.id).values(expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)))
        # Raw SQL preserves SQLite's corrupt storage type without ORM coercion.
        value='x'*1000000 if fault=='oversize' else b'corrupt'
        await db.execute(text(f'UPDATE model_audio_documentation_sources SET {column}=:value WHERE id=:id'),
            {'value':value,'id':sources[0].id})
        engine=db.bind.sync_engine
    if column=='attestation_id':
        async with async_db() as db:await db.execute(text('PRAGMA foreign_keys=ON'))
    bodies=[]
    def trap(connection,cursor,statement,parameters,context,executemany):
        if 'model_audio_documentation_sources.source_id' in statement and 'SELECT model_audio_documentation_sources.id,' in statement:
            bodies.append(statement)
            raise AssertionError('corrupt Source body materialized')
    def no_private_access(*args,**kwargs):
        raise AssertionError('invalid inventory opened private storage')
    event.listen(engine,'before_cursor_execute',trap)
    monkeypatch.setattr(doc,'object_directory',no_private_access)
    try:
        assert await repository.cleanup_settled_audio_documentation()=={'inspected':1,'deleted':0,'unknown':1}
    finally:
        event.remove(engine,'before_cursor_execute',trap)
    assert bodies==[]
    async with async_db() as db:
        current=await db.get(Bundle,row.id)
        assert current.reserved_bytes==doc.RESERVED_BYTES and current.binding_json==row.binding_json
        assert current.bundle_digest==row.bundle_digest and current.revision==1 and current.state=='staged'
    assert {name:(objects/name).read_bytes() for name in before}==before


@pytest.mark.parametrize('async_db',['file'],indirect=True)
async def test_extra_source_denied_before_orm_materialization(historical,async_db,monkeypatch):
    repository,_,row,sources=await settled(historical,async_db)
    objects=Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'
    before={s.object_id:(objects/s.object_id).read_bytes() for s in sources}
    async with async_db() as db:
        await db.execute(update(Bundle).where(Bundle.id==row.id).values(expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)))
        db.add(Source(attestation_id=row.id,ordinal=2,source_id='extra',source_url='https://openrouter.ai',object_id='f'*32+'.source',sha256='a'*64,size_bytes=1))
        engine=db.bind.sync_engine
    def trap(connection,cursor,statement,parameters,context,executemany):
        if 'SELECT model_audio_documentation_sources.id,' in statement:
            raise AssertionError('extra Source body materialized')
    def no_private_access(*args,**kwargs):raise AssertionError('invalid inventory opened private storage')
    event.listen(engine,'before_cursor_execute',trap)
    monkeypatch.setattr(doc,'object_directory',no_private_access)
    try:
        assert await repository.cleanup_settled_audio_documentation()=={'inspected':1,'deleted':0,'unknown':1}
    finally:event.remove(engine,'before_cursor_execute',trap)
    async with async_db() as db:
        current=await db.get(Bundle,row.id)
        assert current.reserved_bytes==doc.RESERVED_BYTES and current.binding_json==row.binding_json
    assert {name:(objects/name).read_bytes() for name in before}==before


@pytest.mark.parametrize('async_db',['file'],indirect=True)
@pytest.mark.parametrize('column',['id','state','error_code','revision','reserved_bytes'])
@pytest.mark.parametrize('fault',['oversize','blob'])
async def test_corrupt_outer_header_is_bounded_before_any_body_or_file(historical,async_db,monkeypatch,column,fault):
    repository,_,row,sources=await settled(historical,async_db)
    objects=Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'
    before={s.object_id:(objects/s.object_id).read_bytes() for s in sources}
    async with async_db() as db:
        if column=='id':await db.execute(text('PRAGMA foreign_keys=OFF'))
        await db.execute(update(Bundle).where(Bundle.id==row.id).values(expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)))
        await db.execute(text(f'UPDATE model_audio_documentation_attestations SET {column}=:value WHERE id=:id'),
            {'value':'x'*1000000 if fault=='oversize' else b'corrupt','id':row.id})
        engine=db.bind.sync_engine
    if column=='id':
        async with async_db() as db:await db.execute(text('PRAGMA foreign_keys=ON'))
    def trap(connection,cursor,statement,parameters,context,executemany):
        if 'SELECT model_audio_documentation_attestations.id,' in statement:
            raise AssertionError('unbounded Bundle header or body loaded')
        if 'SELECT model_audio_documentation_sources.id,' in statement:
            raise AssertionError('Source body loaded after invalid Bundle header')
    def no_private_access(*args,**kwargs):raise AssertionError('invalid header opened private storage')
    event.listen(engine,'before_cursor_execute',trap)
    monkeypatch.setattr(doc,'object_directory',no_private_access)
    try:
        assert await repository.cleanup_settled_audio_documentation()=={'inspected':1,'deleted':0,'unknown':1}
    finally:event.remove(engine,'before_cursor_execute',trap)
    async with async_db() as db:
        current=(await db.execute(select(Bundle.binding_json,Bundle.bundle_digest))).one()
        assert current==(row.binding_json,row.bundle_digest)
        if column=='reserved_bytes':
            header=(await db.execute(text('SELECT typeof(reserved_bytes), length(CAST(reserved_bytes AS BLOB)) FROM model_audio_documentation_attestations'))).one()
            assert header==('text',1000000) if fault=='oversize' else header==('blob',7)
        else:
            assert (await db.execute(select(Bundle.reserved_bytes))).scalar_one()==doc.RESERVED_BYTES
    assert {name:(objects/name).read_bytes() for name in before}==before


def process_cleaner(database_url,workspace,values,mode,barrier,results):
    async def run():
        engine=create_database_engine(database_url)
        shadow_functions_newer_than_floor(engine)
        factory=async_sessionmaker(engine,expire_on_commit=False)
        sessions=0;physical=0;unlinks=0;final_cas=[]
        original_remove=doc.remove_original_sources;original_unlink=doc.os.unlink
        @asynccontextmanager
        async def provider():
            nonlocal sessions
            sessions+=1
            if (mode=='claim' and sessions==1) or (mode=='final' and sessions==2): barrier.wait(10)
            async with factory() as db:
                execute=db.execute
                async def observed(statement,*args,**kwargs):
                    result=await execute(statement,*args,**kwargs)
                    if str(statement).startswith('UPDATE model_audio_documentation_attestations') and statement.compile().params.get('state')=='rejected':
                        final_cas.append(result.rowcount)
                    return result
                db.execute=observed
                try:
                    yield db
                    await db.commit()
                except BaseException:
                    await db.rollback();raise
        def remove(sources):
            nonlocal physical
            physical+=1;return original_remove(sources)
        def unlink(*args,**kwargs):
            nonlocal unlinks
            unlinks+=1
            if mode=='continuation' and unlinks==1: barrier.wait(10)
            return original_unlink(*args,**kwargs)
        doc.remove_original_sources=remove;doc.os.unlink=unlink
        try:
            deleted=await doc.delete_successful(ModelFabricRepository(provider),Bundle.model_validate(values),automatic=False)
            results.put({'pid':os.getpid(),'deleted':int(deleted),'unknown':int(not deleted),'physical':physical,'unlinks':unlinks,'final_cas_rowcounts':final_cas})
        finally: await engine.dispose()
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(settings,'workspace_dir',workspace)
            asyncio.run(run())
    except BaseException as exc: results.put({'pid':os.getpid(),'error':type(exc).__name__})


@pytest.mark.parametrize('async_db',['file'],indirect=True)
@pytest.mark.parametrize('mode',['claim','continuation','final'])
async def test_real_two_process_cleanup_interleavings(historical,async_db,tmp_path,mode):
    _,_,row,sources=await settled(historical,async_db)
    objects=Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'
    before={'row_id':row.id,'revision':row.revision,'state':row.state,'reserved_bytes':row.reserved_bytes,
        'bundle_digest':row.bundle_digest,'inventory':json.loads(row.binding_json)['sources'],
        'physical':[{'object_id':source.object_id,'actual_size':len((objects/source.object_id).read_bytes()),
            'actual_sha256':hashlib.sha256((objects/source.object_id).read_bytes()).hexdigest()} for source in sources]}
    if mode!='claim':
        async with async_db() as db: await db.execute(update(Bundle).where(Bundle.id==row.id).values(state='deleting'))
        row.state='deleting'
    async with async_db() as db: url=str(db.bind.url)
    context=multiprocessing.get_context('spawn');barrier=context.Barrier(2);results=context.Queue()
    children=[context.Process(target=process_cleaner,args=(url,str(settings.workspace_dir),row.model_dump(),mode,barrier,results)) for _ in range(2)]
    for child in children: child.start()
    try:
        for child in children:
            await asyncio.to_thread(child.join,15)
            if child.is_alive(): pytest.fail('bounded cleaner process timed out')
            assert child.exitcode==0
    finally:
        for child in children:
            if child.is_alive(): child.kill()
            child.join(3)
    receipts=[results.get(timeout=3) for _ in children]
    results.close();results.join_thread()
    assert len({r['pid'] for r in receipts})==2 and all('error' not in r for r in receipts),receipts
    assert sum(r['deleted'] for r in receipts)==1 and sum(r['unknown'] for r in receipts)==1,receipts
    assert [count for r in receipts for count in r['final_cas_rowcounts']]==[1]
    if mode=='claim': assert next(r for r in receipts if r['unknown'])['physical']==0
    async with async_db() as db:
        current=await db.get(Bundle,row.id)
        assert current.state=='rejected' and current.revision==2 and current.reserved_bytes==0
    assert not any((Path(settings.workspace_dir)/'.model-fabric/audio-documentation/objects'/s.object_id).exists() for s in sources)
    after={'state':current.state,'revision':current.revision,'reserved_bytes':current.reserved_bytes,
        'original_objects_absent':True}
    (tmp_path/f'actual-process-{mode}.json').write_text(json.dumps({'before':before,'processes':receipts,
        'after':after,'final_rule':'one committed CAS winner; loser fails current witness before stale UPDATE'},indent=2))
