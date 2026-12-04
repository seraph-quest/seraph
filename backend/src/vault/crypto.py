"""Fernet-based encryption for the agent vault."""

import hashlib
import hmac
import logging
import os
import stat

from cryptography.fernet import Fernet

from config.settings import settings
from src.workspace import (
    WorkspaceStateClass,
    canonical_workspace_registry,
    canonical_workspace_root,
)

logger = logging.getLogger(__name__)

# (sha256 of the key bytes, cipher). The cipher is reused only while the key
# material it was built from is unchanged (#1133): a rotated, restored or
# swapped key gives a new cipher on the next call, with no restart and no
# time-based expiry.
_fernet: tuple[bytes, Fernet] | None = None


def _get_fernet() -> Fernet:
    """Return the Fernet cipher for the current vault key.

    Key resolution order:
    1. ``settings.vault_encryption_key`` (explicit env/config)
    2. Key file at ``{workspace_dir}/.vault-key`` (auto-generated on first use)

    The key is resolved on every call and the cached cipher is keyed on a
    digest of its bytes. A malformed key raises ``ValueError`` from
    ``Fernet``; ciphertext from a previous key raises ``InvalidToken``.
    """
    global _fernet
    key = _vault_key()
    fingerprint = hashlib.sha256(key).digest()
    cached = _fernet
    if cached is not None and hmac.compare_digest(cached[0], fingerprint):
        return cached[1]
    cipher = Fernet(key)
    logger.info("Vault cipher initialised for the current vault key")
    _fernet = (fingerprint, cipher)
    return cipher


def vault_key_material() -> bytes:
    """Return the vault master key bytes for derived server keys.

    Resolution matches the vault cipher (configured key, else the 0600
    workspace key file, generated on first use). Raises when the key is
    unreadable or malformed so callers fail closed; never log the value.
    """
    key = _vault_key()
    Fernet(key)
    return key


_MAX_KEY_BYTES = 4096


class VaultKeyMissingError(RuntimeError):
    """The vault key file vanished after this process loaded a cipher.

    A new key is never minted in that case: secrets stored under the lost key
    would stop decrypting, and new secrets would mix key generations. The
    operator restores the key file (or restarts on purpose) instead.
    """


def _new_key() -> bytes:
    return Fernet.generate_key()


def _read_key_file(key_path) -> bytes | None:
    """Bounded ``O_NOFOLLOW`` read of the key file; ``None`` when it is absent.

    Matches the redaction reader: a symlink, a non-regular file or a file
    over 4096 bytes raises ``OSError``.
    """
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise OSError("secure vault-key open is unavailable")
    try:
        key_fd = os.open(key_path, os.O_RDONLY | nofollow)
    except FileNotFoundError:
        return None
    try:
        metadata = os.fstat(key_fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _MAX_KEY_BYTES:
            raise OSError("vault key is not a bounded regular file")
        raw_key = os.read(key_fd, _MAX_KEY_BYTES + 1).strip()
    finally:
        os.close(key_fd)
    if len(raw_key) > _MAX_KEY_BYTES:
        raise OSError("vault key is too large")
    return raw_key


def _create_key_file(key_path) -> None:
    """Publish a new 0600 key file only if none exists (first writer wins).

    The key is written to a private temporary file and hard-linked into
    place, so a concurrent reader never sees a partial key and a racing
    creator never replaces the winner's key.
    """
    directory = os.path.dirname(key_path)
    os.makedirs(directory, exist_ok=True)
    temporary = os.path.join(directory, f".vault-key.{os.getpid()}.{os.urandom(8).hex()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    try:
        try:
            os.write(fd, _new_key())
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(temporary, key_path)
            logger.info("Vault key generated and saved to %s", key_path)
        except FileExistsError:
            pass  # another creator won; its key is read back below
    finally:
        os.unlink(temporary)


def _vault_key() -> bytes:
    key = settings.vault_encryption_key
    if key:
        return key.encode() if isinstance(key, str) else key

    workspace_root = canonical_workspace_root(settings.workspace_dir)
    registry = canonical_workspace_registry(workspace_root)
    if registry.classify_path(".vault-key") is not WorkspaceStateClass.SECRET_RECOVERY:
        raise RuntimeError("vault key path is not owned by the canonical secret/recovery state")
    key_path = workspace_root / ".vault-key"
    raw_key = _read_key_file(key_path)
    if raw_key is None:
        if _fernet is not None:
            raise VaultKeyMissingError(
                "the vault key file is missing after this process loaded a cipher; "
                "restore .vault-key instead of generating a new key"
            )
        _create_key_file(key_path)
        # Always use what is on disk, so racing first uses agree on one key.
        raw_key = _read_key_file(key_path)
        if raw_key is None:
            raise VaultKeyMissingError("the vault key file disappeared during generation")
    return raw_key


def encrypt(plaintext: str) -> str:
    """Encrypt a plaintext string, returning base64-encoded ciphertext."""
    f = _get_fernet()
    return f.encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str) -> str:
    """Decrypt a ciphertext string, returning the original plaintext."""
    f = _get_fernet()
    return f.decrypt(ciphertext.encode()).decode()
