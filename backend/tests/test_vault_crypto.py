"""Tests for vault encryption (src/vault/crypto.py)."""

import os
import tempfile
from unittest.mock import patch

import pytest


class TestEncryptDecrypt:
    def test_roundtrip(self):
        """Encrypt then decrypt returns original plaintext."""
        from cryptography.fernet import Fernet

        key = Fernet.generate_key().decode()

        with patch("src.vault.crypto.settings") as mock_settings:
            mock_settings.vault_encryption_key = key
            mock_settings.workspace_dir = "/tmp"

            # Reset cached fernet
            import src.vault.crypto as mod
            mod._fernet = None

            ciphertext = mod.encrypt("my-secret-token")
            assert ciphertext != "my-secret-token"
            assert mod.decrypt(ciphertext) == "my-secret-token"

            mod._fernet = None

    def test_different_plaintexts_produce_different_ciphertexts(self):
        from cryptography.fernet import Fernet

        key = Fernet.generate_key().decode()

        with patch("src.vault.crypto.settings") as mock_settings:
            mock_settings.vault_encryption_key = key
            mock_settings.workspace_dir = "/tmp"

            import src.vault.crypto as mod
            mod._fernet = None

            c1 = mod.encrypt("secret-a")
            c2 = mod.encrypt("secret-b")
            assert c1 != c2

            mod._fernet = None


class TestAutoKeyGeneration:
    def test_generates_key_file(self):
        """When no key is configured, a key file is auto-generated."""
        with tempfile.TemporaryDirectory() as tmpdir:
            key_path = os.path.join(tmpdir, ".vault-key")

            with patch("src.vault.crypto.settings") as mock_settings:
                mock_settings.vault_encryption_key = ""
                mock_settings.workspace_dir = tmpdir

                import src.vault.crypto as mod
                mod._fernet = None

                plaintext = "auto-key-test"
                ciphertext = mod.encrypt(plaintext)
                assert mod.decrypt(ciphertext) == plaintext
                assert os.path.exists(key_path)

                # Key file should have restricted permissions
                stat = os.stat(key_path)
                assert oct(stat.st_mode & 0o777) == "0o600"

                mod._fernet = None

    def test_reuses_existing_key_file(self):
        """An existing key file is loaded on subsequent inits."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("src.vault.crypto.settings") as mock_settings:
                mock_settings.vault_encryption_key = ""
                mock_settings.workspace_dir = tmpdir

                import src.vault.crypto as mod
                mod._fernet = None

                # First call generates the key
                ciphertext = mod.encrypt("reuse-test")
                mod._fernet = None

                # Second call should reuse the same key and decrypt correctly
                assert mod.decrypt(ciphertext) == "reuse-test"
                mod._fernet = None


class TestCipherFollowsKeyMaterial:
    """#1133: the cached cipher is keyed on the key bytes, with no restart."""

    @pytest.fixture
    def workspace(self, tmp_path, monkeypatch):
        import src.vault.crypto as mod

        monkeypatch.setattr(mod.settings, "vault_encryption_key", "")
        monkeypatch.setattr(mod.settings, "workspace_dir", str(tmp_path))
        monkeypatch.setattr(mod, "_fernet", None)
        return tmp_path

    def test_swapped_key_file_decrypts_with_the_new_key_without_a_restart(self, workspace):
        from cryptography.fernet import Fernet, InvalidToken

        import src.vault.crypto as mod

        old_ciphertext = mod.encrypt("before-rotation")
        old_cipher = mod._get_fernet()
        new_key = Fernet.generate_key()
        (workspace / ".vault-key").write_bytes(new_key)

        # The same process, no reset: the new key is used at once.
        new_ciphertext = mod.encrypt("after-rotation")
        assert Fernet(new_key).decrypt(new_ciphertext.encode()) == b"after-rotation"
        assert mod.decrypt(new_ciphertext) == "after-rotation"
        assert mod._get_fernet() is not old_cipher
        # Ciphertext from the replaced key is a typed, visible failure.
        with pytest.raises(InvalidToken):
            mod.decrypt(old_ciphertext)

    def test_changed_configured_key_selects_a_new_cipher(self, workspace, monkeypatch):
        from cryptography.fernet import Fernet

        import src.vault.crypto as mod

        first, second = Fernet.generate_key().decode(), Fernet.generate_key().decode()
        monkeypatch.setattr(mod.settings, "vault_encryption_key", first)
        first_ciphertext = mod.encrypt("first")
        monkeypatch.setattr(mod.settings, "vault_encryption_key", second)
        second_ciphertext = mod.encrypt("second")

        assert Fernet(first.encode()).decrypt(first_ciphertext.encode()) == b"first"
        assert Fernet(second.encode()).decrypt(second_ciphertext.encode()) == b"second"

    def test_unchanged_key_reuses_one_cipher(self, workspace):
        import src.vault.crypto as mod

        assert mod._get_fernet() is mod._get_fernet()

    def test_malformed_replacement_key_is_a_typed_error_not_a_placeholder(self, workspace):
        import src.vault.crypto as mod

        mod.encrypt("valid key first")
        (workspace / ".vault-key").write_text("not-a-fernet-key")

        with pytest.raises(ValueError):
            mod.encrypt("never stored under a broken key")


class TestKeyFileSafety:
    """#1133 review: never silently mint a second key; read the key file safely."""

    @pytest.fixture
    def workspace(self, tmp_path, monkeypatch):
        import src.vault.crypto as mod

        monkeypatch.setattr(mod.settings, "vault_encryption_key", "")
        monkeypatch.setattr(mod.settings, "workspace_dir", str(tmp_path))
        monkeypatch.setattr(mod, "_fernet", None)
        return tmp_path

    def test_deleted_key_file_after_load_is_a_typed_error_not_a_new_key(self, workspace):
        import src.vault.crypto as mod

        ciphertext = mod.encrypt("stored under the first key")
        (workspace / ".vault-key").unlink()

        with pytest.raises(mod.VaultKeyMissingError):
            mod.encrypt("must not be sealed under a fresh key")
        with pytest.raises(mod.VaultKeyMissingError):
            mod.decrypt(ciphertext)
        assert not (workspace / ".vault-key").exists()
        assert sorted(path.name for path in workspace.iterdir()) == []

    def test_racing_first_generation_agrees_on_one_key(self, workspace, monkeypatch):
        import threading

        from cryptography.fernet import Fernet

        import src.vault.crypto as mod

        # Both threads see the key missing before either creates it: the race
        # is forced, not timed.
        both_saw_missing = threading.Barrier(2)
        real_read = mod._read_key_file
        waited: set[str] = set()

        def gated_read(key_path):
            raw = real_read(key_path)
            name = threading.current_thread().name
            if raw is None and name not in waited:
                waited.add(name)
                both_saw_missing.wait()
            return raw

        monkeypatch.setattr(mod, "_read_key_file", gated_read)
        results: dict[int, bytes] = {}
        errors: list[BaseException] = []

        def first_use(index: int) -> None:
            try:
                results[index] = mod._vault_key()
            except BaseException as exc:  # surfaced below
                errors.append(exc)
                both_saw_missing.abort()

        threads = [threading.Thread(target=first_use, args=(index,), name=f"first-use-{index}") for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        on_disk = (workspace / ".vault-key").read_bytes().strip()
        assert results[0] == results[1] == on_disk
        Fernet(on_disk)
        assert oct((workspace / ".vault-key").stat().st_mode & 0o777) == "0o600"
        assert [path.name for path in workspace.iterdir()] == [".vault-key"]

    def test_symlinked_key_file_is_refused(self, workspace, tmp_path_factory):
        from cryptography.fernet import Fernet

        import src.vault.crypto as mod

        elsewhere = tmp_path_factory.mktemp("elsewhere") / "key"
        elsewhere.write_bytes(Fernet.generate_key())
        (workspace / ".vault-key").symlink_to(elsewhere)

        with pytest.raises(OSError):
            mod.encrypt("never sealed through a symlinked key")

    def test_group_or_other_readable_key_file_is_refused(self, workspace):
        """The reader applies the same handle checks as the startup predicate (#1203)."""
        from cryptography.fernet import Fernet

        import src.vault.crypto as mod

        key = workspace / ".vault-key"
        key.write_bytes(Fernet.generate_key())
        key.chmod(0o640)
        with pytest.raises(OSError, match="not private"):
            mod.encrypt("never sealed under a group-readable key")
        key.chmod(0o600)
        assert mod.decrypt(mod.encrypt("sealed under a private key")) == "sealed under a private key"

    def test_key_file_owned_by_another_user_is_refused(self, workspace, monkeypatch):
        from cryptography.fernet import Fernet

        import src.vault.crypto as mod

        key = workspace / ".vault-key"
        key.write_bytes(Fernet.generate_key())
        key.chmod(0o600)
        monkeypatch.setattr(mod.os, "geteuid", lambda: key.stat().st_uid + 1)
        with pytest.raises(OSError, match="not private"):
            mod.encrypt("never sealed under a foreign key file")

    @pytest.mark.parametrize(("user", "key_owner", "mode", "private"), [
        (1000, 1000, 0o600, True),
        (1000, 1001, 0o600, False),
        (0, 0, 0o600, True),
        (0, 1000, 0o600, True),  # Compose root reading the key native host mode created
        (0, 1001, 0o600, False),  # neither root's nor the workspace owner's
        (0, 1000, 0o640, False),
    ])
    def test_key_ownership_rule_matches_startup_and_preflight(
            self, workspace, monkeypatch, user, key_owner, mode, private):
        """The workspace directory belongs to uid 1000 in every case (#1203)."""
        from cryptography.fernet import Fernet
        from types import SimpleNamespace

        import production_preflight
        import src.vault.crypto as mod
        from config.settings import settings
        from src.runtime_plugins import worker

        key = workspace / ".vault-key"
        key.write_bytes(Fernet.generate_key())
        key.chmod(mode)
        real_stat, real_fstat = os.stat, os.fstat
        inodes = {real_stat(key).st_ino: key_owner, real_stat(workspace).st_ino: 1000}

        def owned(info):
            if info.st_ino not in inodes:
                return info
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_ino=info.st_ino,
                                   st_dev=info.st_dev, st_nlink=info.st_nlink, st_uid=inodes[info.st_ino])

        monkeypatch.setattr(settings, "vault_encryption_key", "")
        with monkeypatch.context() as scoped:
            scoped.setattr(os, "geteuid", lambda: user)
            scoped.setattr(os, "stat", lambda *args, **kwargs: owned(real_stat(*args, **kwargs)))
            scoped.setattr(os, "fstat", lambda fd: owned(real_fstat(fd)))
            startup = worker._vault_key_resolves("vault")
            preflight = production_preflight._channel_signing_check({"WORKSPACE_DIR": str(workspace)})
            try:
                read = mod._read_key_file(str(key)) is not None
            except OSError:
                read = False
        assert (startup, preflight.status, read) == (
            (None, "ready", True) if private else ("vault_key_unsafe", "invalid", False))

    def test_oversized_key_file_is_refused(self, workspace):
        import src.vault.crypto as mod

        (workspace / ".vault-key").write_bytes(b"A" * 4097)

        with pytest.raises(OSError):
            mod.encrypt("never sealed under an unbounded key file")

    def test_empty_key_file_after_load_is_a_typed_error_not_a_new_key(self, workspace):
        import src.vault.crypto as mod

        mod.encrypt("stored under the first key")
        (workspace / ".vault-key").write_bytes(b"")

        with pytest.raises(mod.VaultKeyMissingError):
            mod.encrypt("must not be sealed under a fresh key")
        assert (workspace / ".vault-key").read_bytes() == b""

    def test_first_generation_needs_no_hard_link_or_temporary_file(self, workspace, monkeypatch):
        """#1422: works on filesystems without hard links; nothing extra is left."""
        import os

        import src.vault.crypto as mod

        def no_links(*_args, **_kwargs):
            raise OSError("hard links are not supported here")

        monkeypatch.setattr(os, "link", no_links)
        monkeypatch.setattr(os, "unlink", no_links)
        assert mod.decrypt(mod.encrypt("first use")) == "first use"
        assert [path.name for path in workspace.iterdir()] == [".vault-key"]

    def test_a_key_read_only_through_vault_key_material_counts_as_loaded(self, workspace):
        """#1422: signers and HKDF users never build a cipher, but their key read still counts."""
        import src.vault.crypto as mod

        material = mod.vault_key_material()
        assert (workspace / ".vault-key").read_bytes().strip() == material
        (workspace / ".vault-key").unlink()

        with pytest.raises(mod.VaultKeyMissingError):
            mod.vault_key_material()
        with pytest.raises(mod.VaultKeyMissingError):
            mod.encrypt("must not be sealed under a fresh key")
        assert sorted(path.name for path in workspace.iterdir()) == []

    def test_an_unlockable_workspace_directory_is_a_typed_operator_error(self, workspace, monkeypatch):
        """#1422: NFS/CIFS/FUSE may refuse flock on a directory; first-key creation says what to do."""
        import errno

        import src.vault.crypto as mod

        def refuse(_fd, _operation):
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(mod.fcntl, "flock", refuse)
        with pytest.raises(mod.VaultKeyLockUnavailableError) as refused:
            mod.encrypt("never sealed without the creation lock")
        assert "VAULT_ENCRYPTION_KEY" in str(refused.value) and ".vault-key" in str(refused.value)
        assert isinstance(refused.value.__cause__, OSError)
        assert sorted(path.name for path in workspace.iterdir()) == []
        # An existing key needs no lock: reads still work on such a filesystem.
        from cryptography.fernet import Fernet

        (workspace / ".vault-key").write_bytes(Fernet.generate_key())
        (workspace / ".vault-key").chmod(0o600)  # an operator-placed key is private (#1203)
        assert mod.decrypt(mod.encrypt("read path")) == "read path"
