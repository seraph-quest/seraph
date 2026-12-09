"""Tests for VaultRepository (src/vault/repository.py)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.audit.repository import audit_repository
from src.vault.repository import VaultRepository
from tests.support.db import install_fake_session


@pytest.fixture
def repo():
    return VaultRepository()


def _identity_encrypt(plaintext: str) -> str:
    return f"ENC:{plaintext}"


def _identity_decrypt(ciphertext: str) -> str:
    return ciphertext.removeprefix("ENC:")


@pytest.fixture(autouse=True)
def mock_crypto():
    """Replace real crypto with identity functions for repository tests."""
    with patch("src.vault.repository.encrypt", side_effect=_identity_encrypt), \
         patch("src.vault.repository.decrypt", side_effect=_identity_decrypt):
        yield


class TestStore:
    async def test_new_secret(self, async_db, repo):
        secret = await repo.store("api_key", "sk-123", description="Test key")
        assert secret.key == "api_key"
        assert secret.encrypted_value == "ENC:sk-123"
        assert secret.description == "Test key"

        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_succeeded"
            and event["tool_name"] == "vault:secrets"
            and event["details"]["operation"] == "store"
            and event["details"]["action"] == "created"
            and event["details"]["description_present"] is True
            for event in events
        )

    async def test_upsert_overwrites(self, async_db, repo):
        await repo.store("token", "old-value")
        await repo.store("token", "new-value")
        result = await repo.get("token")
        assert result == "new-value"

    async def test_upsert_updates_description(self, async_db, repo):
        await repo.store("token", "val", description="v1")
        await repo.store("token", "val", description="v2")
        keys = await repo.list_keys()
        assert keys[0]["description"] == "v2"

    async def test_commit_failure_logs_failed_not_success(self, repo, monkeypatch):
        result = MagicMock()
        result.scalars.return_value.first.return_value = None
        fake_db = MagicMock()
        fake_db.execute = AsyncMock(return_value=result)
        fake_db.flush = AsyncMock()
        fake_db.add = MagicMock()

        # The real get_session commits the fake's unit of work, and the commit fails.
        fake_db.commit = AsyncMock(side_effect=RuntimeError("commit failed"))
        fake_db.rollback = AsyncMock()
        fake_db.info = {}
        install_fake_session(monkeypatch, lambda: fake_db)

        with patch("src.vault.repository._log_vault_event", new=AsyncMock()) as mock_log_event:
            with pytest.raises(RuntimeError, match="commit failed"):
                await repo.store("token", "value")

        assert not any(
            call.args == ("succeeded", "store")
            for call in mock_log_event.await_args_list
        )
        assert any(
            call.args == ("failed", "store") and call.kwargs["error"] == "commit failed"
            for call in mock_log_event.await_args_list
        )


class TestGet:
    async def test_existing(self, async_db, repo):
        await repo.store("my_key", "my_value")
        result = await repo.get("my_key")
        assert result == "my_value"

    async def test_nonexistent(self, async_db, repo):
        result = await repo.get("nope")
        assert result is None

        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_empty_result"
            and event["tool_name"] == "vault:secrets"
            and event["details"]["operation"] == "get"
            and event["details"]["reason"] == "missing_secret"
            for event in events
        )

    async def test_decrypt_failure_logs_runtime_audit(self, async_db, repo):
        await repo.store("broken", "value")

        with patch("src.vault.repository.decrypt", side_effect=ValueError("bad decrypt")):
            with pytest.raises(ValueError, match="bad decrypt"):
                await repo.get("broken")

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "integration_failed"
            and event["tool_name"] == "vault:secrets"
            and event["details"]["operation"] == "get"
            and event["details"]["error"] == "bad decrypt"
            for event in events
        )


class TestListKeys:
    async def test_empty(self, async_db, repo):
        keys = await repo.list_keys()
        assert keys == []

    async def test_returns_metadata_not_values(self, async_db, repo):
        await repo.store("secret_a", "value_a", description="A")
        await repo.store("secret_b", "value_b", description="B")
        keys = await repo.list_keys()
        assert len(keys) == 2
        for entry in keys:
            assert "key" in entry
            assert "description" in entry
            assert "created_at" in entry
            assert "updated_at" in entry
            assert "encrypted_value" not in entry
            assert "value" not in entry


class TestListSecretValues:
    async def test_skips_undecryptable_rows(self, async_db, repo):
        await repo.store("good", "value-a")
        await repo.store("bad", "value-b")

        def _decrypt_or_fail(ciphertext: str) -> str:
            if ciphertext == "ENC:value-a":
                return "value-a"
            raise ValueError("bad row")

        with patch("src.vault.repository.decrypt", side_effect=_decrypt_or_fail):
            values = await repo.list_secret_values()

        assert values == [("good", "value-a")]

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "integration_succeeded"
            and event["tool_name"] == "vault:secrets"
            and event["details"]["operation"] == "list_secret_values"
            and event["details"]["decryptable_count"] == 1
            and event["details"]["undecryptable_count"] == 1
            for event in events
        )

    async def test_audit_inside_the_callers_write_is_deferred_not_waited_out_or_lost(
        self, async_db, repo, monkeypatch,
    ):
        """A Board write redacts through the vault while it holds SQLite's writer
        lock. The vault's audit event must not wait on that lock (the whole busy
        timeout, and then the event was lost); it is written after the caller's
        transaction ends.
        """
        from sqlalchemy import update

        from src.db.engine import get_session
        from src.db.models import Secret
        from src.utils.background import drain_tracked_tasks

        await repo.store("api_key", "sk-123456")
        caller = asyncio.current_task()
        caller_holds_lock = False
        attempts = []
        original_log_event = audit_repository.log_event

        async def watched_log_event(**kwargs):
            if (kwargs.get("details") or {}).get("operation") == "list_secret_values":
                # (made by the caller's own task, made while the caller still
                # holds the writer lock)
                attempts.append((asyncio.current_task() is caller, caller_holds_lock))
            return await original_log_event(**kwargs)

        monkeypatch.setattr(audit_repository, "log_event", watched_log_event)
        async with get_session() as db:
            await db.execute(update(Secret).values(description="held by the caller"))
            caller_holds_lock = True
            assert await repo.list_secret_values() == [("api_key", "sk-123456")]
            await db.commit()
            caller_holds_lock = False
        await drain_tracked_tasks(timeout_seconds=30)

        events = await audit_repository.list_events(limit=10)
        persisted = [event["details"]["operation"] for event in events
                     if event["tool_name"] == "vault:secrets"].count("list_secret_values")
        assert (attempts, persisted) == ([(False, False)], 1), (
            "audit attempts as (by the caller's task, under the caller's lock), and events persisted")


class TestDelete:
    async def test_success(self, async_db, repo):
        await repo.store("to_delete", "val")
        assert await repo.delete("to_delete") is True
        assert await repo.get("to_delete") is None

    async def test_nonexistent(self, async_db, repo):
        assert await repo.delete("nope") is False

    async def test_commit_failure_logs_failed_not_success(self, repo, monkeypatch):
        result = MagicMock()
        result.scalars.return_value.first.return_value = MagicMock()
        fake_db = MagicMock()
        fake_db.execute = AsyncMock(return_value=result)
        fake_db.delete = AsyncMock()

        # The real get_session commits the fake's unit of work, and the commit fails.
        fake_db.commit = AsyncMock(side_effect=RuntimeError("commit failed"))
        fake_db.rollback = AsyncMock()
        fake_db.info = {}
        install_fake_session(monkeypatch, lambda: fake_db)

        with patch("src.vault.repository._log_vault_event", new=AsyncMock()) as mock_log_event:
            with pytest.raises(RuntimeError, match="commit failed"):
                await repo.delete("token")

        assert not any(
            call.args == ("succeeded", "delete")
            for call in mock_log_event.await_args_list
        )
        assert any(
            call.args == ("failed", "delete") and call.kwargs["error"] == "commit failed"
            for call in mock_log_event.await_args_list
        )


class TestExists:
    async def test_existing(self, async_db, repo):
        await repo.store("exists_key", "val")
        assert await repo.exists("exists_key") is True

    async def test_nonexistent(self, async_db, repo):
        assert await repo.exists("nope") is False


class TestBoundedSnapshotByteLimit:
    """The 16384 limit counts stored bytes, on the image's SQLite 3.40.1 too."""

    async def _put(self, async_db, encrypted_value):
        from src.db.models import Secret
        async with async_db() as db:
            db.add(Secret(key="audio_key", owner_principal_id="owner-1", encrypted_value=encrypted_value))
            await db.commit()

    async def test_ascii_value_within_limit_is_returned(self, async_db, repo):
        await self._put(async_db, "ENC:sk-abc")
        snapshot = await repo.bounded_snapshot("audio_key", owner_principal_id="owner-1")
        assert snapshot is not None and snapshot.value == "sk-abc"

    async def test_multibyte_value_at_byte_limit_reaches_decryption(self, async_db, repo):
        # 8192 two-byte characters: 16384 bytes, inside the limit. It is then
        # refused as an invalid credential, not as oversized.
        await self._put(async_db, "é" * 8192)
        with pytest.raises(ValueError, match="audio_metadata_credential_invalid"):
            await repo.bounded_snapshot("audio_key", owner_principal_id="owner-1")

    async def test_multibyte_value_over_byte_limit_is_oversized(self, async_db, repo):
        # 8193 characters is under 16384 characters but 16386 bytes.
        await self._put(async_db, "é" * 8193)
        with pytest.raises(ValueError, match="audio_metadata_credential_oversized"):
            await repo.bounded_snapshot("audio_key", owner_principal_id="owner-1")

    async def test_missing_secret_is_none(self, async_db, repo):
        assert await repo.bounded_snapshot("audio_key", owner_principal_id="owner-1") is None
