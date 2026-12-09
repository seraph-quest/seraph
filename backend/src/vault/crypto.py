"""Fernet-based encryption for the agent vault."""

import fcntl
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
# time-based expiry. It is also this process's "key loaded" mark: every key
# read sets it, cipher users and ``vault_key_material`` callers alike (#1422),
# so a key file that disappears afterwards is never replaced by a new key.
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
    return _cipher_for(_vault_key())


def _cipher_for(key: bytes) -> Fernet:
    """The cipher for ``key``, recorded as the key this process loaded."""
    global _fernet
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
    # Validates the key (a malformed key raises) and marks it loaded (#1422).
    _cipher_for(key)
    return key


_MAX_KEY_BYTES = 4096


class VaultKeyLockUnavailableError(RuntimeError):
    """The workspace directory cannot be locked to create the first vault key.

    Some network and FUSE filesystems (NFS, some CIFS mounts) refuse ``flock``
    on a directory. Creation fails closed; the operator supplies the key.
    """


class VaultKeyMissingError(RuntimeError):
    """The vault key file vanished after this process loaded a cipher.

    A new key is never minted in that case: secrets stored under the lost key
    would stop decrypting, and new secrets would mix key generations. The
    operator restores the key file (or restarts on purpose) instead.
    """


def _new_key() -> bytes:
    return Fernet.generate_key()


def key_file_is_private(metadata: os.stat_result, key_path) -> bool:
    """No group/other bits, and owned by the backend user (#1203).

    A root backend (Compose) also accepts the owner of the workspace directory:
    native host mode creates the key as the operator in the same workspace, and
    that user can replace the file anyway. ``production_preflight`` repeats
    this rule because it runs without the settings and crypto dependencies.
    """
    if metadata.st_mode & 0o077:
        return False
    user = os.geteuid()
    return metadata.st_uid == user or (
        user == 0 and metadata.st_uid == os.stat(os.path.dirname(key_path)).st_uid)


def _read_key_file(key_path) -> bytes | None:
    """Bounded ``O_NOFOLLOW`` read of the key file; ``None`` when it is absent.

    Like the redaction reader, a symlink, a non-regular file or a file over
    4096 bytes raises ``OSError``. So does a file that fails
    ``key_file_is_private``.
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
        if not key_file_is_private(metadata, key_path):
            raise OSError("vault key file is not private to the backend user")
        raw_key = os.read(key_fd, _MAX_KEY_BYTES + 1).strip()
    finally:
        os.close(key_fd)
    if len(raw_key) > _MAX_KEY_BYTES:
        raise OSError("vault key is too large")
    return raw_key


def _create_key_file(key_path, *, may_create: bool) -> bytes:
    """Create the 0600 key file if none exists, and return the key on disk.

    Creation is serialised by an exclusive ``flock`` on the workspace
    directory (threads and processes alike): under it the file is re-read,
    and only if it is still absent or empty is a key written with
    ``O_CREAT | O_EXCL`` and fsynced.  Every racing first use therefore
    returns the winner's key.  No temporary file or hard link is used, so
    nothing extra is left in the workspace and filesystems without hard
    links work.
    """
    directory = os.path.dirname(key_path)
    os.makedirs(directory, exist_ok=True)
    directory_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise VaultKeyLockUnavailableError(
                f"cannot lock the workspace directory to create the vault key ({exc.strerror or exc}); "
                "set VAULT_ENCRYPTION_KEY or create .vault-key in the workspace"
            ) from exc
        existing = _read_key_file(key_path)
        if existing:
            return existing
        if not may_create:
            raise VaultKeyMissingError(
                "the vault key file is empty after this process loaded a cipher; "
                "restore .vault-key instead of generating a new key"
            )
        if existing is not None:
            # An empty file is a creator that died before writing: replace it.
            os.unlink(key_path)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, stat.S_IRUSR | stat.S_IWUSR)
        try:
            key = _new_key()
            os.write(fd, key)
            os.fsync(fd)
        finally:
            os.close(fd)
        logger.info("Vault key generated and saved to %s", key_path)
        return key
    finally:
        os.close(directory_fd)  # releases the lock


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
    if raw_key:
        return raw_key
    if raw_key is None and _fernet is not None:
        raise VaultKeyMissingError(
            "the vault key file is missing after this process loaded a cipher; "
            "restore .vault-key instead of generating a new key"
        )
    # Absent before first use, or empty while another first use is writing
    # it: the locked path returns the one key on disk.
    return _create_key_file(key_path, may_create=_fernet is None)


def ensure_vault_key() -> None:
    """Create the key file if no key is configured or stored yet."""
    _vault_key()


def encrypt(plaintext: str) -> str:
    """Encrypt a plaintext string, returning base64-encoded ciphertext."""
    f = _get_fernet()
    return f.encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str) -> str:
    """Decrypt a ciphertext string, returning the original plaintext."""
    f = _get_fernet()
    return f.decrypt(ciphertext.encode()).decode()
