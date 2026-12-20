"""Forward-only file SQLite migration, rollback and older issuer denial."""
import ast
from datetime import datetime, timedelta, timezone
import subprocess
from pathlib import Path
import uuid
import pytest
from sqlalchemy import Column, String, DateTime, Boolean, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import declarative_base
from src.db.engine import _ensure_operator_session_columns, _ensure_operator_principals, create_database_engine, get_session
from tests.support.db import install_database
from src.db.models import OperatorSession
from src.auth import service

OLD_SCHEMA = '''CREATE TABLE operator_sessions (id VARCHAR PRIMARY KEY, token_hash VARCHAR UNIQUE NOT NULL,
created_at DATETIME NOT NULL, last_seen_at DATETIME NOT NULL, idle_expires_at DATETIME NOT NULL,
absolute_expires_at DATETIME NOT NULL, revoked_at DATETIME, replaced_by_id VARCHAR, is_bearer_tombstone BOOLEAN NOT NULL DEFAULT 0)'''

@pytest.mark.asyncio
async def test_existing_principals_migration_reopen_and_actual_older_auth_fail_closed(tmp_path, monkeypatch):
    path = tmp_path/'seraph.db'
    engine = create_async_engine('sqlite+aiosqlite:///'+str(path))
    now = datetime.now(timezone.utc)
    async with engine.begin() as db:
        await db.exec_driver_sql(OLD_SCHEMA)
        for identifier, replaced, tombstone in [('root-original', None, False), ('root-legacy', 'root-original', False), ('bearer-tombstone', 'root-original', True)]:
            await db.execute(text('INSERT INTO operator_sessions VALUES (:id,:hash,:now,:now,:end,:end,NULL,:replaced,:tombstone)'),
                {'id':identifier,'hash':service._token_hash(identifier),'now':now,'end':now+timedelta(hours=1),'replaced':replaced,'tombstone':tombstone})
        await _ensure_operator_session_columns(db)
        await _ensure_operator_principals(db)
        await _ensure_operator_principals(db)
    await engine.dispose()
    # Reopen the migrated file as the default database (#1241).
    engine = create_database_engine('sqlite+aiosqlite:///'+str(path))
    install_database(monkeypatch, engine)
    sessions = get_session
    monkeypatch.setattr(service.settings, 'operator_auth_secret', 'migration-test')
    Base = declarative_base()
    class LegacySession(Base):
        __tablename__ = 'operator_sessions'
        id = Column(String, primary_key=True, default=lambda: uuid.uuid4().hex)
        token_hash = Column(String)
        created_at = Column(DateTime, default=lambda: now)
        last_seen_at = Column(DateTime, default=lambda: now)
        idle_expires_at = Column(DateTime)
        absolute_expires_at = Column(DateTime)
        revoked_at = Column(DateTime)
        replaced_by_id = Column(String)
        is_bearer_tombstone = Column(Boolean, default=False)
    # Execute the actual pinned pre-#900 auth functions against a mapper with
    # their original columns. No facade writes a new principal on their behalf.
    old_source = subprocess.check_output(['git','show','2e4f71bb:backend/src/auth/service.py'], cwd=Path(__file__).resolve().parents[2], text=True)
    namespace = dict(vars(service), OperatorSession=LegacySession, get_session=sessions)
    names = {'create_session','authenticate_token','_find_token_record','_operator_for_record','_principal'}
    for node in ast.parse(old_source).body:
        if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name in names:
            exec(compile(ast.Module(body=[node], type_ignores=[]), 'pre900_auth.py', 'exec'), namespace)
    with pytest.raises(service.AuthFailure, match='session_revoked'):
        await namespace['authenticate_token']('root-original', touch=False)
    with pytest.raises(IntegrityError, match='operator_principal_migration_required'):
        await namespace['create_session']()
    token, current = await service.create_session()
    assert current.principal.principal_id.startswith('operator:root:')
    async with sessions() as db:
        rows = (await db.execute(select(OperatorSession))).scalars().all()
        assert len(rows) == 4 and len({row.principal_id for row in rows}) == 4
        old = await db.get(OperatorSession, 'root-original')
        assert old.revoked_at is not None and old.operator_identity_id is None
        assert old.legacy_owner_principal_id == 'operator:single'
        assert (await db.get(OperatorSession,'bearer-tombstone')).legacy_owner_principal_id is None
    guard = Path(__file__).resolve().parents[2]/'scripts/operator_schema_guard.py'
    refusal = subprocess.run(['python3',str(guard),str(path),'--runtime-schema','0'],capture_output=True,text=True)
    assert refusal.returncode == 1 and 'restore' in refusal.stderr
    assert subprocess.run(['python3',str(guard),str(path)],capture_output=True).returncode == 0
    assert 'operator_schema_guard.py' in (guard.parent.parent/'manage.sh').read_text()
    await engine.dispose()

@pytest.mark.asyncio
async def test_migration_failure_rolls_back_schema_and_bearer_revocation(tmp_path):
    engine = create_async_engine('sqlite+aiosqlite:///'+str(tmp_path/'seraph.db'))
    now = datetime.now(timezone.utc)
    async with engine.begin() as db:
        await db.exec_driver_sql(OLD_SCHEMA)
        await db.execute(text('INSERT INTO operator_sessions VALUES (:id,:hash,:now,:now,:end,:end,NULL,NULL,0)'),
            {'id':'migration-owner','hash':service._token_hash('migration-owner'),'now':now,'end':now+timedelta(hours=1)})
    with pytest.raises(RuntimeError, match='injected'):
        async with engine.begin() as db:
            await db.exec_driver_sql('BEGIN IMMEDIATE')
            await _ensure_operator_session_columns(db)
            await _ensure_operator_principals(db)
            raise RuntimeError('injected migration interruption')
    async with engine.begin() as db:
        cols = {row[1] for row in (await db.exec_driver_sql('PRAGMA table_info(operator_sessions)')).fetchall()}
        assert 'principal_id' not in cols
        assert (await db.exec_driver_sql('SELECT revoked_at FROM operator_sessions')).scalar_one() is None
        await db.exec_driver_sql('BEGIN IMMEDIATE')
        await _ensure_operator_session_columns(db)
        await _ensure_operator_principals(db)
    async with engine.begin() as db:
        assert (await db.exec_driver_sql('SELECT revoked_at FROM operator_sessions')).scalar_one() is not None
    await engine.dispose()

@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['operator:single', 'operator:root:bad???owner', None])
async def test_malformed_persisted_principal_blocks_startup(tmp_path, bad):
    engine = create_async_engine('sqlite+aiosqlite:///'+str(tmp_path/'seraph.db'))
    async with engine.begin() as db:
        await db.exec_driver_sql(OLD_SCHEMA)
        await db.exec_driver_sql('ALTER TABLE operator_sessions ADD COLUMN principal_id VARCHAR')
        await db.exec_driver_sql('ALTER TABLE operator_sessions ADD COLUMN legacy_owner_principal_id VARCHAR')
        await db.execute(text('INSERT INTO operator_sessions (id,token_hash,created_at,last_seen_at,idle_expires_at,absolute_expires_at,principal_id) VALUES (:id,:hash,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,:bad)'), {'id':'malformed-owner','hash':'hash','bad':bad})
    with pytest.raises(RuntimeError, match='malformed'):
        async with engine.begin() as db: await _ensure_operator_principals(db)
    await engine.dispose()


def test_schema_guard_reads_a_cleanly_closed_wal_workspace(tmp_path):
    """#1165: a WAL database closed cleanly has no -wal/-shm; mode=ro alone can't open it."""
    import sqlite3
    path = tmp_path / 'seraph.db'
    db = sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA user_version=900')
    db.execute('create table operator_sessions(principal_id text)')
    db.commit()
    db.close()
    assert not Path(str(path) + '-wal').exists()
    guard = Path(__file__).resolve().parents[2]/'scripts/operator_schema_guard.py'
    assert subprocess.run(['python3', str(guard), str(path)], capture_output=True).returncode == 0
    refusal = subprocess.run(['python3', str(guard), str(path), '--runtime-schema', '0'], capture_output=True, text=True)
    assert refusal.returncode == 1 and 'restore' in refusal.stderr


def test_schema_guard_starts_a_workspace_past_the_legacy_retirement(tmp_path):
    """#1211: the retirement writes user_version 901; manage.sh must still start it, and refuse anything newer."""
    import sqlite3
    from src.db.engine import LEGACY_RETIRED_SCHEMA
    path = tmp_path / 'seraph.db'
    db = sqlite3.connect(path)
    db.execute('create table operator_sessions(principal_id text)')
    db.execute(f'PRAGMA user_version={LEGACY_RETIRED_SCHEMA}')
    db.commit()
    db.close()
    guard = Path(__file__).resolve().parents[2]/'scripts/operator_schema_guard.py'
    started = subprocess.run(['python3', str(guard), str(path)], capture_output=True, text=True)
    assert started.returncode == 0, started.stderr
    # A release that reads only 900 (v2026.12.2 and older) refuses it.
    older = subprocess.run(['python3', str(guard), str(path), '--runtime-schema', '900'], capture_output=True, text=True)
    assert older.returncode == 1 and 'restore' in older.stderr
    db = sqlite3.connect(path)
    db.execute(f'PRAGMA user_version={LEGACY_RETIRED_SCHEMA + 1}')
    db.commit()
    db.close()
    assert subprocess.run(['python3', str(guard), str(path)], capture_output=True).returncode == 1
