"""Persisted extension runtime state helpers."""

from __future__ import annotations

import json
import hashlib
import fcntl
import os
import re
import stat
from contextlib import contextmanager
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from config.settings import settings

STATE_FILE_NAME = "extensions-state.json"
_REASON_MAX_LENGTH = 160
_SENSITIVE_DETAIL_KEYS = {
    "authorization",
    "api_key",
    "apikey",
    "x-api-key",
    "auth_header",
    "credential",
    "error",
    "headers",
    "message",
    "password",
    "private_key",
    "path",
    "reason",
    "resume_message",
    "secret",
    "summary",
    "token",
    "url",
}
_ERROR_SCOPE_KEYS = {"error", "original_error", "cause", "details", "exception", "failure"}
_SAFE_ERROR_KEYS = {
    "code",
    "type",
    "error_code",
    "error_type",
    "reason_code",
    "status_code",
}
_PRIVATE_PATH_PATTERN = re.compile(
    r"(^|[\s'\"=:])"
    r"((?:/(?:Users|private|tmp|var|home|etc|Volumes|opt|run|srv)/[^\s'\",;)]*"
    r"|~/?[^\s'\",;)]*"
    r"|[A-Za-z]:\\[^\s'\",;)]*))"
)
_EXTERNAL_URL_PATTERN = re.compile(r"https?://[^\s'\",;)\]}]+", re.IGNORECASE)
_SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(authorization|api[_-]?key|access[_-]?token|client[_-]?secret|password|secret|token)"
    r"(\s*[:=]\s*)[^\s,;]+"
)
_SENSITIVE_BARE_VALUE_PATTERN = re.compile(
    r"(?i)(?:bearer\s+[A-Za-z0-9._~+/=-]{8,}|(?:secret|token|password)[-_][A-Za-z0-9._~+/=-]{6,})"
)
_SAFE_EXECUTION_BOUNDARY_ENUMS = frozenset(
    {
        "secret_injection",
        "secret_management",
        "secret_ref_migration",
        "secret_read",
    }
)
_SAFE_LIFECYCLE_SUMMARIES = frozenset(
    {
        "Managed connector is configured but disabled.",
        "Managed connector configuration is valid and ready.",
        "Contribution conflicts with another definition.",
    }
)


class ExtensionStateRevisionConflict(RuntimeError):
    """Raised when a state write races a newer persisted snapshot."""

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(f"extension state revision changed (expected {expected}, actual {actual})")


def _safe_reason(reason: Any, *, default: str = "operator lifecycle request") -> str:
    """Persist a bounded reason without retaining operator-supplied text."""

    text = " ".join(str(reason or "").split())[:_REASON_MAX_LENGTH]
    if not text:
        return default
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"{default} (input:{digest})"


def _redacted_text(value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    return f"[redacted:{digest}]"


def _redact_inline_text(value: str) -> str:
    """Remove identifiable paths, URLs, and inline secret assignments."""
    text = _PRIVATE_PATH_PATTERN.sub(
        lambda match: f"{match.group(1)}[private path:{hashlib.sha256(match.group(2).encode('utf-8')).hexdigest()[:16]}]",
        value,
    )
    text = _EXTERNAL_URL_PATTERN.sub(
        lambda match: f"[redacted url:{hashlib.sha256(match.group(0).encode('utf-8')).hexdigest()[:16]}]",
        text,
    )
    text = _SENSITIVE_ASSIGNMENT_PATTERN.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[redacted]",
        text,
    )
    return _SENSITIVE_BARE_VALUE_PATTERN.sub("[redacted]", text)


def redact_lifecycle_error_text(value: Any) -> str:
    """Redact a scalar lifecycle error using the shared text contract."""
    return _redact_inline_text(str(value))


def redact_lifecycle_receipt_value(
    value: Any,
    *,
    key: str | None = None,
    _error_scope: bool = False,
) -> Any:
    """Recursively redact lifecycle state and API receipt values.

    Error-like branches are treated as sensitive by default, including
    ``original_error``, ``cause``, and nested ``details``. Only explicit safe
    ``code``/``type`` fields survive so operators retain a stable failure
    classification without exposing exception text, paths, or credentials.
    """
    key_text = str(key or "").strip().lower()
    sensitive_key = (
        key_text in _SENSITIVE_DETAIL_KEYS
        or "reason" in key_text
        or "url" in key_text
        or "secret" in key_text
        or "token" in key_text
        or "credential" in key_text
    )
    error_scope = _error_scope or key_text in _ERROR_SCOPE_KEYS
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for item_key, item in value.items():
            normalized_key = str(item_key)
            normalized_lower = normalized_key.lower()
            if error_scope and normalized_lower in _SAFE_ERROR_KEYS:
                result[normalized_key] = item if isinstance(item, (str, int, float, bool)) or item is None else str(item)
                continue
            result[normalized_key] = redact_lifecycle_receipt_value(
                item,
                key=normalized_key,
                _error_scope=error_scope,
            )
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [
            redact_lifecycle_receipt_value(item, key=key, _error_scope=error_scope)
            for item in value
        ]
    if isinstance(value, (bytes, bytearray)):
        return f"[binary:{len(value)} bytes]"
    if isinstance(value, str):
        if key_text == "summary" and not error_scope and value in _SAFE_LIFECYCLE_SUMMARIES:
            return value
        if (
            key_text == "execution_boundaries"
            and not error_scope
            and value in _SAFE_EXECUTION_BOUNDARY_ENUMS
        ):
            return value
        if error_scope or sensitive_key:
            return _redacted_text(value)
        return _redact_inline_text(value)
    return value


def _safe_detail_value(key: str, value: Any) -> Any:
    return redact_lifecycle_receipt_value(value, key=key)


def _safe_lifecycle_details(details: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(details, dict):
        return {}
    return {
        str(key): _safe_detail_value(str(key), value)
        for key, value in details.items()
    }


def state_path() -> str:
    return os.path.join(settings.workspace_dir, STATE_FILE_NAME)


def load_extension_state_payload() -> dict[str, Any]:
    path = state_path()
    if not os.path.exists(path):
        return {"extensions": {}}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {"extensions": {}}
    if not isinstance(payload, dict):
        return {"extensions": {}}
    extensions = payload.get("extensions")
    if not isinstance(extensions, dict):
        payload["extensions"] = {}
    revision = payload.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        payload["revision"] = 0
    return payload


def _state_revision(payload: Mapping[str, Any]) -> int:
    revision = payload.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        return 0
    return revision


class ExtensionStateBusy(RuntimeError):
    """Visible immediate contention; callers must not automatically retry."""
    code = "extension_state_busy"


@contextmanager
def held_extension_state_lock(*, shared: bool):
    """Nonblocking lock on the existing state inode, always outside SQL.

    Both reader staging and every publication use this one lock. A synchronous
    exclusive waiter cannot block an event loop holding an async shared scope.
    """
    path = state_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    descriptor = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    acquired = False
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise OSError("extension state lock ownership is unsafe")
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError as exc:
            raise ExtensionStateBusy("extension_state_busy") from exc
        yield
    finally:
        if acquired:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def open_state_staging_file(path: str | os.PathLike[str]) -> tuple[int, str]:
    """A new private file beside ``path`` to write its next content to (#1138).

    It has the staging name the workspace registry declares, so one left by a crash
    never blocks a backup. The caller holds the exclusive state lock, so an existing
    file of that name is such a leftover.
    """
    parent, name = os.path.split(os.fspath(path))
    temporary_path = os.path.join(parent or ".", f".{name}.{os.getpid()}.tmp")
    try:
        os.unlink(temporary_path)
    except FileNotFoundError:
        pass
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    return os.open(temporary_path, flags, 0o600), temporary_path


def save_extension_state_payload(
    payload: dict[str, Any],
    *,
    expected_revision: int | None = None,
) -> int:
    """Atomically persist extension state and return its new revision.

    The JSON state file is intentionally still the canonical extension-state
    surface, but writes now use a small optimistic CAS fence.  Existing
    callers may omit ``expected_revision`` and retain their previous behavior;
    pairing mutations pass the loaded revision so concurrent rotate/revoke
    operations fail closed instead of silently overwriting one another.
    """
    payload = payload if isinstance(payload, dict) else {"extensions": {}}
    extensions = payload.get("extensions")
    if not isinstance(extensions, dict):
        payload["extensions"] = {}
    path = state_path()
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    # The revision check and replacement must share an inter-process lock. A
    # temporary-file replace alone prevents torn JSON but still lets two
    # writers read the same revision and both report success.
    with held_extension_state_lock(shared=False):
        current_revision = 0
        try:
            with open(path, "r", encoding="utf-8") as handle:
                existing = json.load(handle)
            if isinstance(existing, dict):
                current_revision = _state_revision(existing)
        except (OSError, json.JSONDecodeError):
            current_revision = 0
        if expected_revision is not None and expected_revision != current_revision:
            raise ExtensionStateRevisionConflict(expected_revision, current_revision)
        new_revision = current_revision + 1
        payload["revision"] = new_revision
        fd, temporary_path = open_state_staging_file(path)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, path)
        finally:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
        return new_revision


def extension_state_entries(payload: dict[str, Any]) -> dict[str, Any]:
    extensions = payload.get("extensions")
    if not isinstance(extensions, dict):
        payload["extensions"] = {}
        return payload["extensions"]
    return extensions


def extension_state_entry(
    payload: dict[str, Any],
    extension_id: str,
    *,
    create: bool = False,
) -> dict[str, Any] | None:
    extensions = extension_state_entries(payload)
    entry = extensions.get(extension_id)
    if isinstance(entry, dict):
        return entry
    if not create:
        return None
    entry = {}
    extensions[extension_id] = entry
    return entry


def extension_governance_entry(
    state_entry: dict[str, Any] | None,
    *,
    create: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(state_entry, dict):
        return None
    governance = state_entry.get("governance")
    if isinstance(governance, dict):
        return governance
    if not create:
        return None
    governance = {}
    state_entry["governance"] = governance
    return governance


def mark_extension_governance_reviewed(
    payload: dict[str, Any],
    extension_id: str,
    *,
    digest: str,
    key_id: str,
    permission_fingerprint: str | None = None,
    reviewed_by: str | None = None,
    reviewed_at: str | None = None,
) -> dict[str, Any]:
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    governance = extension_governance_entry(state_entry, create=True)
    assert governance is not None
    governance["review_status"] = "approved"
    governance["reviewed_digest"] = digest
    governance["reviewed_key_id"] = key_id
    if permission_fingerprint:
        governance["reviewed_permission_fingerprint"] = permission_fingerprint
    if reviewed_by:
        governance["reviewed_by"] = reviewed_by
    if reviewed_at:
        governance["reviewed_at"] = reviewed_at
    governance.pop("revoked", None)
    return governance


def revoke_extension_governance(
    payload: dict[str, Any],
    extension_id: str,
    *,
    digest: str | None = None,
    key_id: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    governance = extension_governance_entry(state_entry, create=True)
    assert governance is not None
    governance["revoked"] = True
    if digest:
        revoked_digests = governance.get("revoked_digests")
        if not isinstance(revoked_digests, list):
            revoked_digests = []
            governance["revoked_digests"] = revoked_digests
        if digest not in revoked_digests:
            revoked_digests.append(digest)
    if key_id:
        revoked_key_ids = governance.get("revoked_key_ids")
        if not isinstance(revoked_key_ids, list):
            revoked_key_ids = []
            governance["revoked_key_ids"] = revoked_key_ids
        if key_id not in revoked_key_ids:
            revoked_key_ids.append(key_id)
    if reason:
        governance["revocation_reason"] = _safe_reason(reason, default="operator governance revocation")
    return governance


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def extension_lifecycle_entry(
    state_entry: dict[str, Any] | None,
    *,
    create: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(state_entry, dict):
        return None
    lifecycle = state_entry.get("lifecycle")
    if isinstance(lifecycle, dict):
        return lifecycle
    if not create:
        return None
    lifecycle = {}
    state_entry["lifecycle"] = lifecycle
    return lifecycle


def append_extension_lifecycle_event(
    payload: dict[str, Any],
    extension_id: str,
    *,
    action: str,
    status: str,
    actor: str = "operator",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    lifecycle = extension_lifecycle_entry(state_entry, create=True)
    assert lifecycle is not None
    events = lifecycle.get("events")
    if not isinstance(events, list):
        events = []
        lifecycle["events"] = events
    event = {
        "id": f"extension-lifecycle:{extension_id}:{action}:{len(events) + 1}",
        "action": action,
        "status": status,
        "actor": actor,
        "created_at": _utc_now(),
        "details": _safe_lifecycle_details(details),
    }
    events.append(event)
    lifecycle["last_event"] = event
    return event


def add_extension_rollback_snapshot(
    payload: dict[str, Any],
    extension_id: str,
    *,
    snapshot_id: str,
    snapshot_path: str,
    version: str | None,
    digest: str | None,
    reason: str,
    created_by: str = "system",
) -> dict[str, Any]:
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    lifecycle = extension_lifecycle_entry(state_entry, create=True)
    assert lifecycle is not None
    snapshots = lifecycle.get("rollback_snapshots")
    if not isinstance(snapshots, list):
        snapshots = []
        lifecycle["rollback_snapshots"] = snapshots
    snapshot = {
        "id": snapshot_id,
        "path": snapshot_path,
        "version": version,
        "digest": digest,
        "reason": _safe_reason(reason, default="rollback snapshot"),
        "created_by": created_by,
        "created_at": _utc_now(),
    }
    snapshots.insert(0, snapshot)
    lifecycle["rollback_snapshots"] = snapshots[:10]
    lifecycle["last_rollback_snapshot"] = snapshot
    return snapshot


def set_extension_quarantine(
    payload: dict[str, Any],
    extension_id: str,
    *,
    active: bool,
    reason: str,
    actor: str = "operator",
    digest: str | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    lifecycle = extension_lifecycle_entry(state_entry, create=True)
    assert lifecycle is not None
    quarantine = {
        "active": active,
        "state": "quarantined" if active else "cleared",
        "reason": _safe_reason(reason),
        "actor": actor,
        "digest": digest,
        "version": version,
        "updated_at": _utc_now(),
    }
    lifecycle["quarantine"] = quarantine
    return quarantine


def extension_quarantine_active(state_entry: dict[str, Any] | None) -> bool:
    lifecycle = extension_lifecycle_entry(state_entry, create=False)
    quarantine = lifecycle.get("quarantine") if isinstance(lifecycle, dict) else None
    return isinstance(quarantine, dict) and bool(quarantine.get("active"))


def connector_state_entry(
    state_entry: dict[str, Any] | None,
    reference: str,
    *,
    create: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(state_entry, dict):
        return None
    connector_state = state_entry.get("connector_state")
    if not isinstance(connector_state, dict):
        if not create:
            return None
        connector_state = {}
        state_entry["connector_state"] = connector_state
    entry = connector_state.get(reference)
    if isinstance(entry, dict):
        return entry
    if not create:
        return None
    entry = {}
    connector_state[reference] = entry
    return entry


def connector_enabled_override(
    state_entry: dict[str, Any] | None,
    reference: str,
) -> bool | None:
    entry = connector_state_entry(state_entry, reference, create=False)
    if not isinstance(entry, dict):
        return None
    enabled = entry.get("enabled")
    return enabled if isinstance(enabled, bool) else None


def set_connector_enabled_override(
    payload: dict[str, Any],
    extension_id: str,
    reference: str,
    *,
    enabled: bool,
) -> None:
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    connector_entry = connector_state_entry(state_entry, reference, create=True)
    assert connector_entry is not None
    connector_entry["enabled"] = enabled


def connector_enabled_overrides(
    state_by_id: dict[str, Any] | None,
) -> dict[tuple[str, str], bool]:
    if not isinstance(state_by_id, dict):
        return {}
    overrides: dict[tuple[str, str], bool] = {}
    for extension_id, raw_entry in state_by_id.items():
        if not isinstance(extension_id, str) or not isinstance(raw_entry, dict):
            continue
        connector_state = raw_entry.get("connector_state")
        if not isinstance(connector_state, dict):
            continue
        for reference, raw_state in connector_state.items():
            if not isinstance(reference, str) or not isinstance(raw_state, dict):
                continue
            enabled = raw_state.get("enabled")
            if isinstance(enabled, bool):
                overrides[(extension_id, reference)] = enabled
    return overrides


def node_adapter_pairing_entry(
    state_entry: dict[str, Any] | None,
    *,
    reference: str,
    name: str,
    create: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(state_entry, dict):
        return None
    pairings = state_entry.get("node_pairings")
    if not isinstance(pairings, dict):
        if not create:
            return _legacy_node_adapter_pairing_entry(state_entry, reference=reference, name=name)
        pairings = {}
        state_entry["node_pairings"] = pairings
    for key in (reference, name):
        entry = pairings.get(key)
        if isinstance(entry, dict):
            return entry
    if not create:
        return _legacy_node_adapter_pairing_entry(state_entry, reference=reference, name=name)
    entry: dict[str, Any] = {"name": name, "reference": reference}
    pairings[reference] = entry
    return entry


def _legacy_node_adapter_pairing_entry(
    state_entry: dict[str, Any],
    *,
    reference: str,
    name: str,
) -> dict[str, Any] | None:
    pairings = state_entry.get("pairings")
    if isinstance(pairings, dict):
        node_pairings = pairings.get("node_adapters")
        if isinstance(node_pairings, dict):
            for key in (reference, name):
                entry = node_pairings.get(key)
                if isinstance(entry, dict):
                    return entry
    connector_state = state_entry.get("connector_state")
    if isinstance(connector_state, dict):
        connector_entry = connector_state.get(reference)
        if isinstance(connector_entry, dict) and isinstance(connector_entry.get("pairing"), dict):
            return connector_entry["pairing"]
    return None


def set_node_adapter_pairing_entry(
    payload: dict[str, Any],
    *,
    extension_id: str,
    reference: str,
    name: str,
    pairing: dict[str, Any],
) -> dict[str, Any]:
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    entry = node_adapter_pairing_entry(state_entry, reference=reference, name=name, create=True)
    assert entry is not None
    entry.clear()
    entry.update(pairing)
    entry.setdefault("name", name)
    entry.setdefault("reference", reference)
    return entry


def revoke_node_adapter_pairing_entry(
    payload: dict[str, Any],
    *,
    extension_id: str,
    reference: str,
    name: str,
    reason: str = "",
    revoked_at: str = "",
    owner_principal_id: str | None = None,
) -> dict[str, Any]:
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    if owner_principal_id is not None and not owner_principal_id.strip():
        raise ValueError("owner_principal_id must not be blank")
    clean_owner = owner_principal_id.strip() if isinstance(owner_principal_id, str) else None

    def _owner_matches(target: dict[str, Any]) -> bool:
        if clean_owner is None:
            return True
        return str(target.get("owner_principal_id") or "").strip() == clean_owner

    def _mark_revoked(target: dict[str, Any]) -> None:
        target.setdefault("name", name)
        target.setdefault("reference", reference)
        target["revoked"] = True
        target["trusted"] = False
        target["trust_state"] = "untrusted"
        target["pairing_state"] = "revoked"
        # Keep the canonical lifecycle field in sync with the legacy operator
        # fields.  Pairing validation reads this field first so revocation takes
        # effect on the very next ingest, including requests using the old secret.
        target["lifecycle"] = "revoked"
        if reason:
            target["revocation_reason"] = _safe_reason(reason, default="node adapter revocation")
        if revoked_at:
            target["revoked_at"] = revoked_at

    entry = node_adapter_pairing_entry(
        state_entry,
        reference=reference,
        name=name,
        create=(clean_owner is None),
    )
    revoked_result: dict[str, Any] = {}
    if isinstance(entry, dict) and _owner_matches(entry):
        _mark_revoked(entry)
        revoked_result = entry

    # Cascade revocation to matching keyed device pairings bound to this adapter
    # reference (scoped to `owner_principal_id` whenever provided; `None` is
    # reserved for host-local reset).
    by_device = state_entry.get("node_pairings_by_device")
    if isinstance(by_device, dict):
        for candidate in by_device.values():
            if not isinstance(candidate, dict):
                continue
            entry_ref = candidate.get("reference")
            if entry_ref and entry_ref != reference:
                continue
            if not _owner_matches(candidate):
                continue
            _mark_revoked(candidate)
            if not revoked_result:
                revoked_result = candidate
    return revoked_result


def node_adapter_device_pairings(
    state_entry: dict[str, Any] | None,
    *,
    reference: str,
    name: str,
) -> dict[str, dict[str, Any]]:
    """Return all pairings for an adapter keyed by ``device_id``.

    Reads both the multi-device ``node_pairings_by_device`` map and the legacy
    single-slot ``node_pairings[reference]`` entry so existing single-node
    installs remain 100% readable without forced migration.
    """
    if not isinstance(state_entry, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    by_device = state_entry.get("node_pairings_by_device")
    if isinstance(by_device, dict):
        for raw_device_id, raw_entry in by_device.items():
            if not isinstance(raw_device_id, str) or not raw_device_id.strip():
                continue
            if not isinstance(raw_entry, dict) or not raw_entry:
                continue
            entry_ref = raw_entry.get("reference")
            if isinstance(entry_ref, str) and entry_ref and entry_ref != reference:
                continue
            result[raw_device_id.strip()] = raw_entry

    legacy = node_adapter_pairing_entry(state_entry, reference=reference, name=name, create=False)
    if isinstance(legacy, dict) and legacy:
        legacy_device_id = str(legacy.get("device_id") or "").strip()
        if legacy_device_id and legacy_device_id not in result:
            result[legacy_device_id] = legacy
    return result


def node_adapter_pairing_entry_for_device(
    state_entry: dict[str, Any] | None,
    *,
    reference: str,
    name: str,
    device_id: str | None = None,
    pairing_id: str | None = None,
    create: bool = False,
) -> dict[str, Any] | None:
    """Resolve one pairing entry by ``device_id`` and/or ``pairing_id`` with legacy fallback.

    When both ``device_id`` and ``pairing_id`` are supplied, BOTH must match
    the same entry (fail-closed AND semantics).
    """
    if not isinstance(state_entry, dict):
        return None
    clean_device = device_id.strip() if isinstance(device_id, str) and device_id.strip() else None
    clean_pairing = pairing_id.strip() if isinstance(pairing_id, str) and pairing_id.strip() else None
    if clean_device is None and clean_pairing is None:
        return node_adapter_pairing_entry(state_entry, reference=reference, name=name, create=create)

    def _matches(candidate: dict[str, Any]) -> bool:
        entry_ref = candidate.get("reference")
        if entry_ref and entry_ref != reference:
            return False
        cand_dev = str(candidate.get("device_id") or "").strip()
        cand_pair = str(candidate.get("pairing_id") or "").strip()
        if clean_device is not None and cand_dev != clean_device:
            return False
        if clean_pairing is not None and cand_pair != clean_pairing:
            return False
        return True

    by_device = state_entry.get("node_pairings_by_device")
    if isinstance(by_device, dict):
        if clean_device is not None:
            candidate = by_device.get(clean_device)
            if isinstance(candidate, dict):
                return candidate if _matches(candidate) else None
        elif clean_pairing is not None:
            for candidate in by_device.values():
                if isinstance(candidate, dict) and _matches(candidate):
                    return candidate

    legacy = node_adapter_pairing_entry(state_entry, reference=reference, name=name, create=False)
    if isinstance(legacy, dict) and legacy and _matches(legacy):
        return legacy

    if not create or clean_device is None:
        return None
    if not isinstance(by_device, dict):
        by_device = {}
        state_entry["node_pairings_by_device"] = by_device
    entry: dict[str, Any] = {"name": name, "reference": reference, "device_id": clean_device}
    by_device[clean_device] = entry
    return entry


def set_node_adapter_device_pairing_entry(
    payload: dict[str, Any],
    *,
    extension_id: str,
    reference: str,
    name: str,
    device_id: str,
    pairing: dict[str, Any],
) -> dict[str, Any]:
    """Persist a device-keyed pairing while preserving any prior legacy single-slot device."""
    clean_device = device_id.strip()
    if not clean_device:
        raise ValueError("device_id_required")
    state_entry = extension_state_entry(payload, extension_id, create=True)
    assert state_entry is not None
    by_device = state_entry.get("node_pairings_by_device")
    if not isinstance(by_device, dict):
        by_device = {}
        state_entry["node_pairings_by_device"] = by_device

    # Migrate any existing legacy scalar slot into node_pairings_by_device so
    # pairing a second device never clobbers the first device.
    legacy = node_adapter_pairing_entry(state_entry, reference=reference, name=name, create=False)
    if isinstance(legacy, dict) and legacy:
        legacy_device_id = str(legacy.get("device_id") or "").strip()
        if legacy_device_id and legacy_device_id != clean_device and legacy_device_id not in by_device:
            copied = dict(legacy)
            copied.setdefault("name", name)
            copied.setdefault("reference", reference)
            by_device[legacy_device_id] = copied

    entry = by_device.get(clean_device)
    if not isinstance(entry, dict):
        entry = {}
        by_device[clean_device] = entry
    entry.clear()
    entry.update(pairing)
    entry["device_id"] = clean_device
    entry.setdefault("name", name)
    entry.setdefault("reference", reference)

    # Keep the legacy scalar slot in sync only when it is empty or already
    # refers to this exact device (never clobber a non-empty legacy record with
    # a missing/empty device_id).
    if not isinstance(legacy, dict) or not legacy or str(legacy.get("device_id") or "").strip() == clean_device:
        set_node_adapter_pairing_entry(
            payload,
            extension_id=extension_id,
            reference=reference,
            name=name,
            pairing=dict(entry),
        )
    return entry


def revoke_node_adapter_device_pairing_entry(
    payload: dict[str, Any],
    *,
    extension_id: str,
    reference: str,
    name: str,
    device_id: str | None = None,
    pairing_id: str | None = None,
    reason: str = "",
    revoked_at: str = "",
) -> dict[str, Any] | None:
    """Revoke one device-keyed pairing (and the legacy scalar slot if it matches)."""
    state_entry = extension_state_entry(payload, extension_id, create=False)
    if not isinstance(state_entry, dict):
        return None
    entry = node_adapter_pairing_entry_for_device(
        state_entry,
        reference=reference,
        name=name,
        device_id=device_id,
        pairing_id=pairing_id,
        create=False,
    )
    if not isinstance(entry, dict) or not entry:
        return None

    def _apply_revoke(target: dict[str, Any]) -> None:
        target.setdefault("name", name)
        target.setdefault("reference", reference)
        target["revoked"] = True
        target["trusted"] = False
        target["trust_state"] = "untrusted"
        target["pairing_state"] = "revoked"
        target["lifecycle"] = "revoked"
        if reason:
            target["revocation_reason"] = _safe_reason(reason, default="node adapter revocation")
        if revoked_at:
            target["revoked_at"] = revoked_at

    _apply_revoke(entry)
    target_device = str(entry.get("device_id") or "").strip()
    target_pairing = str(entry.get("pairing_id") or "").strip()
    legacy = node_adapter_pairing_entry(state_entry, reference=reference, name=name, create=False)
    if isinstance(legacy, dict) and legacy is not entry:
        legacy_dev = str(legacy.get("device_id") or "").strip()
        legacy_pair = str(legacy.get("pairing_id") or "").strip()
        if (target_device and legacy_dev == target_device) or (target_pairing and legacy_pair == target_pairing):
            _apply_revoke(legacy)
    return entry


def clear_node_adapter_pairing_entry(
    payload: dict[str, Any],
    *,
    extension_id: str,
    reference: str,
    name: str,
    owner_principal_id: str | None = None,
    device_id: str | None = None,
    pairing_id: str | None = None,
) -> bool:
    state_entry = extension_state_entry(payload, extension_id, create=False)
    if not isinstance(state_entry, dict):
        return False
    if owner_principal_id is not None and not owner_principal_id.strip():
        raise ValueError("owner_principal_id must not be blank")
    clean_owner = owner_principal_id.strip() if isinstance(owner_principal_id, str) else None
    clean_device = device_id.strip() if isinstance(device_id, str) and device_id.strip() else None
    clean_pairing = pairing_id.strip() if isinstance(pairing_id, str) and pairing_id.strip() else None

    def _matches(candidate: Any) -> bool:
        if not isinstance(candidate, dict):
            return clean_owner is None and clean_device is None and clean_pairing is None
        entry_ref = candidate.get("reference")
        if entry_ref and entry_ref != reference:
            return False
        if clean_owner is not None and str(candidate.get("owner_principal_id") or "").strip() != clean_owner:
            return False
        if clean_device is not None and str(candidate.get("device_id") or "").strip() != clean_device:
            return False
        if clean_pairing is not None and str(candidate.get("pairing_id") or "").strip() != clean_pairing:
            return False
        return True

    removed = False
    pairings = state_entry.get("node_pairings")
    if isinstance(pairings, dict):
        for key in (reference, name):
            if key in pairings and _matches(pairings.get(key)):
                pairings.pop(key, None)
                removed = True
    by_device = state_entry.get("node_pairings_by_device")
    if isinstance(by_device, dict):
        to_remove = [
            dev_key
            for dev_key, candidate in by_device.items()
            if isinstance(candidate, dict) and _matches(candidate)
        ]
        for dev_key in to_remove:
            by_device.pop(dev_key, None)
            removed = True
    legacy_pairings = state_entry.get("pairings")
    if isinstance(legacy_pairings, dict):
        node_pairings = legacy_pairings.get("node_adapters")
        if isinstance(node_pairings, dict):
            for key in (reference, name):
                if key in node_pairings and _matches(node_pairings.get(key)):
                    node_pairings.pop(key, None)
                    removed = True
    connector_state = state_entry.get("connector_state")
    if isinstance(connector_state, dict):
        connector_entry = connector_state.get(reference)
        if isinstance(connector_entry, dict) and "pairing" in connector_entry and _matches(connector_entry.get("pairing")):
            connector_entry.pop("pairing", None)
            removed = True
    return removed
