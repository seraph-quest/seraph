"""MCP server management API — CRUD + test endpoints."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from datetime import timezone
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from src.api.capabilities import _require_authenticated_capability_operator
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.audit.formatting import redact_for_audit
from src.auth.middleware import (
    MCP_SERVE_TOKEN_ID_RE,
    MCP_SERVE_VAULT_PREFIX,
    McpServeScope,
    is_mcp_serve_token_revoked,
    mcp_serve_vault_key,
    register_mcp_serve_token,
    revoke_mcp_serve_token,
)
from src.auth.service import bind_operator_principal
from src.audit.runtime import log_integration_event
from src.connectors.mcp_cards import build_card
from src.observer.manager import context_manager
from src.tools.mcp_client import ManagedMCPClient
from src.tools.mcp_manager import MCPManager, MCPToolReallowConflict, mcp_manager
from src.utils.clock import get_clock
from src.vault.repository import vault_repository

router = APIRouter()

_ENV_PLACEHOLDER_RE = re.compile(r"\$\{(\w+)\}")
_VAULT_PLACEHOLDER_RE = re.compile(r"\$\{vault:([A-Za-z0-9_.:-]+)\}")
_MANAGED_SENSITIVE_HEADER_VALUE_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9_-]*\s+)?(?:\$\{\w+\}|\$\{vault:[A-Za-z0-9_.:-]+\})$"
)
_SENSITIVE_HEADER_NAMES = {
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-auth-token",
}


def _packaged_server_detail(name: str, config: dict[str, object], *, action: str) -> str:
    extension_label = (
        str(config.get("extension_display_name"))
        if isinstance(config.get("extension_display_name"), str) and str(config.get("extension_display_name")).strip()
        else str(config.get("extension_id") or "extension package")
    )
    return (
        f"Server '{name}' is managed by {extension_label}; "
        f"use the extension connector lifecycle instead of raw MCP {action}."
    )


def _managed_host_server_detail(name: str, action: str) -> str:
    return (
        f"Server '{name}' is managed by seraph.plugins.yaml / seraph-mcp-host; "
        f"edit seraph.plugins.yaml and use POST /api/mcp/reload instead of raw MCP {action}."
    )


class AddServerRequest(BaseModel):
    name: str
    url: str
    description: str = ""
    enabled: bool = True
    headers: dict[str, str] | None = None
    auth_hint: str = ""


class UpdateServerRequest(BaseModel):
    enabled: bool | None = None
    url: str | None = None
    description: str | None = None
    headers: dict[str, str] | None = None


class SetTokenRequest(BaseModel):
    token: str


class ReallowDriftedToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_current_digest: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")


class PluginsConfigValidateRequest(BaseModel):
    raw_yaml: str | None = None
    config: dict[str, object] | None = None


class PluginsConfigUpdateRequest(BaseModel):
    expected_revision: str
    raw_yaml: str | None = None
    config: dict[str, object] | None = None


_NO_STORE_HEADERS = {"Cache-Control": "no-store"}
logger = logging.getLogger(__name__)


class CreateMcpServeTokenRequest(BaseModel):
    """Operator request to mint a scoped `seraph-mcp-serve` bearer token."""

    model_config = ConfigDict(extra="forbid")

    scopes: list[str]
    label: str | None = Field(default=None, max_length=128)


class McpServeTokenSummary(BaseModel):
    """Redacted metadata projection for an active `seraph-mcp-serve` token."""

    model_config = ConfigDict(extra="forbid")

    token_id: str
    scopes: list[str]
    created_at: str
    label: str | None = None
    operator_session_id: str
    active: bool = True


class McpServeTokenCreatedResponse(McpServeTokenSummary):
    """One-time response carrying the plaintext token on mint only."""

    token: str


class McpServeTokenListResponse(BaseModel):
    """Owner-scoped listing of active `seraph-mcp-serve` tokens (zero secrets)."""

    model_config = ConfigDict(extra="forbid")

    tokens: list[McpServeTokenSummary]


def _parse_requested_mcp_serve_scopes(raw_scopes: list[str]) -> list[McpServeScope]:
    allowed = sorted(scope.value for scope in McpServeScope)
    if not raw_scopes:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "mcp_serve_scope_invalid",
                "message": "At least one valid scope is required.",
                "allowed_scopes": allowed,
            },
            headers=_NO_STORE_HEADERS,
        )
    parsed: set[McpServeScope] = set()
    invalid: list[str] = []
    for raw in raw_scopes:
        candidate = raw.strip()
        try:
            parsed.add(McpServeScope(candidate))
        except ValueError:
            invalid.append(raw)
    if invalid:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "mcp_serve_scope_invalid",
                "message": f"Unknown scope(s): {', '.join(invalid)}",
                "allowed_scopes": allowed,
            },
            headers=_NO_STORE_HEADERS,
        )
    return sorted(parsed, key=lambda scope: scope.value)


def _plugins_config_path():
    import os
    from pathlib import Path
    from config.settings import settings

    return Path(
        settings.plugins_config_path.strip()
        or os.path.join(settings.workspace_dir, "seraph.plugins.yaml")
    )


def _is_sensitive_header_name(name: str) -> bool:
    normalized = name.strip().lower()
    return (
        normalized in _SENSITIVE_HEADER_NAMES
        or "token" in normalized
        or "secret" in normalized
        or "api-key" in normalized
    )


def _uses_managed_credential_placeholder(value: str) -> bool:
    return bool(_MANAGED_SENSITIVE_HEADER_VALUE_RE.fullmatch(value.strip()))


def _validate_header_credentials(headers: dict[str, str] | None) -> list[str]:
    if headers is None:
        return []
    issues: list[str] = []
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        if not _is_sensitive_header_name(key):
            continue
        if _uses_managed_credential_placeholder(value):
            continue
        issues.append(
            f"Sensitive header '{key}' must use ${{ENV_VAR}} or ${{vault:key}}; "
            "use the token endpoint for bearer-token setup."
        )
    return issues


def _validate_mcp_endpoint_url(url: str) -> list[str]:
    """Validate MCP endpoints against the shared site/network guard."""
    return MCPManager.endpoint_policy_issues(url)


@router.post("/mcp/serve-tokens", response_model=McpServeTokenCreatedResponse, status_code=201)
async def create_mcp_serve_token(
    req: CreateMcpServeTokenRequest,
    request: Request,
    response: Response,
) -> McpServeTokenCreatedResponse:
    """Mint an owner- and session-bound scoped `seraph-mcp-serve` bearer token.

    Persists metadata and SHA-256 digest only under ``seraph/mcp-serve/<token_id>``
    and returns the plaintext token once (never persisted in plaintext or logged).
    """
    response.headers["Cache-Control"] = "no-store"
    try:
        operator = _require_authenticated_capability_operator(request)
    except HTTPException as exc:
        merged_headers = {**(exc.headers or {}), **_NO_STORE_HEADERS}
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=merged_headers) from exc

    parsed_scopes = _parse_requested_mcp_serve_scopes(req.scopes)
    scope_values = [scope.value for scope in parsed_scopes]
    clean_label = req.label.strip() or None if req.label is not None else None
    owner_principal_id = operator.principal.principal_id
    operator_session_id = operator.session_id

    token_id = f"mcp_tok_{uuid4().hex}"
    plaintext_token = f"seraph_mcp_{secrets.token_urlsafe(32)}"
    token_sha256 = hashlib.sha256(plaintext_token.encode("utf-8")).hexdigest()
    now = get_clock().now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    created_at = now.isoformat().replace("+00:00", "Z")
    vault_key = mcp_serve_vault_key(token_id)

    vault_payload: dict[str, Any] = {
        "token_id": token_id,
        "token_sha256": token_sha256,
        "scopes": scope_values,
        "owner_principal_id": owner_principal_id,
        "operator_session_id": operator_session_id,
        "active": True,
        "created_at": created_at,
        "label": clean_label,
    }
    await vault_repository.store(
        vault_key,
        json.dumps(vault_payload, sort_keys=True, separators=(",", ":")),
        description="Scoped seraph-mcp-serve bearer token metadata and hash",
        owner_principal_id=owner_principal_id,
    )
    try:
        register_mcp_serve_token(
            token=plaintext_token,
            scopes=parsed_scopes,
            owner_principal_id=owner_principal_id,
            operator_session_id=operator_session_id,
            token_id=token_id,
        )
    except Exception:
        try:
            await vault_repository.delete(vault_key, owner_principal_id=owner_principal_id)
        except Exception:
            logger.warning(
                "Failed to roll back vault entry after mcp_serve token registration error (binding_id=%s)",
                token_id,
            )
        raise

    tokens = set_runtime_context(
        operator_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, operator_session_id),
    )
    try:
        await log_integration_event(
            integration_type="mcp_serve_token",
            name="mint",
            outcome="succeeded",
            session_id=operator_session_id,
            principal_id=owner_principal_id,
            details=redact_for_audit(
                {
                    "binding_id": token_id,
                    "scopes": scope_values,
                    "label_present": clean_label is not None,
                }
            ),
        )
    finally:
        reset_runtime_context(tokens)

    return McpServeTokenCreatedResponse(
        token_id=token_id,
        token=plaintext_token,
        scopes=scope_values,
        created_at=created_at,
        label=clean_label,
        operator_session_id=operator_session_id,
        active=True,
    )


@router.get("/mcp/serve-tokens", response_model=McpServeTokenListResponse)
async def list_mcp_serve_tokens(
    request: Request,
    response: Response,
) -> McpServeTokenListResponse:
    """List the authenticated operator's active `seraph-mcp-serve` tokens (zero secrets)."""
    response.headers["Cache-Control"] = "no-store"
    try:
        operator = _require_authenticated_capability_operator(request)
    except HTTPException as exc:
        merged_headers = {**(exc.headers or {}), **_NO_STORE_HEADERS}
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=merged_headers) from exc

    owner_principal_id = operator.principal.principal_id
    rows = await vault_repository.list_by_prefix(
        MCP_SERVE_VAULT_PREFIX,
        owner_principal_id=owner_principal_id,
    )
    summaries: list[McpServeTokenSummary] = []
    for key, raw_val, row_owner in rows:
        if row_owner != owner_principal_id:
            continue
        expected_id = key.removeprefix(MCP_SERVE_VAULT_PREFIX)
        if not MCP_SERVE_TOKEN_ID_RE.fullmatch(expected_id):
            continue
        if is_mcp_serve_token_revoked(expected_id):
            continue
        try:
            item = json.loads(raw_val)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("active", True) is not True:
            continue
        if item.get("token_id") != expected_id or item.get("owner_principal_id") != owner_principal_id:
            continue
        raw_scopes = item.get("scopes")
        created_at = item.get("created_at")
        operator_session_id = item.get("operator_session_id")
        if (
            not isinstance(raw_scopes, list)
            or not isinstance(created_at, str)
            or not isinstance(operator_session_id, str)
        ):
            continue
        valid_scopes: list[str] = []
        scope_ok = True
        for scope_item in raw_scopes:
            if not isinstance(scope_item, str):
                scope_ok = False
                break
            try:
                valid_scopes.append(McpServeScope(scope_item).value)
            except ValueError:
                scope_ok = False
                break
        if not scope_ok or not valid_scopes:
            continue
        raw_label = item.get("label")
        label = raw_label if isinstance(raw_label, str) and raw_label.strip() else None
        summaries.append(
            McpServeTokenSummary(
                token_id=expected_id,
                scopes=sorted(set(valid_scopes)),
                created_at=created_at,
                label=label,
                operator_session_id=operator_session_id,
                active=True,
            )
        )
    summaries.sort(key=lambda entry: (entry.created_at, entry.token_id), reverse=True)
    return McpServeTokenListResponse(tokens=summaries)


@router.delete("/mcp/serve-tokens/{token_id}")
async def delete_mcp_serve_token(
    token_id: str,
    request: Request,
    response: Response,
) -> dict[str, str]:
    """Revoke and delete an operator-owned `seraph-mcp-serve` token."""
    response.headers["Cache-Control"] = "no-store"
    try:
        operator = _require_authenticated_capability_operator(request)
    except HTTPException as exc:
        merged_headers = {**(exc.headers or {}), **_NO_STORE_HEADERS}
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=merged_headers) from exc

    clean_id = token_id.strip()
    if not MCP_SERVE_TOKEN_ID_RE.fullmatch(clean_id):
        raise HTTPException(
            status_code=404,
            detail={"code": "mcp_serve_token_not_found"},
            headers=_NO_STORE_HEADERS,
        )

    owner_principal_id = operator.principal.principal_id
    operator_session_id = operator.session_id
    vault_key = mcp_serve_vault_key(clean_id)
    token_sha256: str | None = None
    existing_raw = await vault_repository.get(vault_key, owner_principal_id=owner_principal_id)
    if existing_raw is not None:
        try:
            existing_item = json.loads(existing_raw)
        except ValueError:
            existing_item = None
        if isinstance(existing_item, dict):
            raw_digest = existing_item.get("token_sha256")
            if isinstance(raw_digest, str) and re.fullmatch(r"[0-9a-f]{64}", raw_digest.strip().lower()):
                token_sha256 = raw_digest.strip().lower()
    deleted = await vault_repository.delete(vault_key, owner_principal_id=owner_principal_id)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail={"code": "mcp_serve_token_not_found"},
            headers=_NO_STORE_HEADERS,
        )

    revoke_mcp_serve_token(clean_id, token_sha256=token_sha256)
    tokens = set_runtime_context(
        operator_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, operator_session_id),
    )
    try:
        await log_integration_event(
            integration_type="mcp_serve_token",
            name="revoke",
            outcome="succeeded",
            session_id=operator_session_id,
            principal_id=owner_principal_id,
            details=redact_for_audit({"binding_id": clean_id}),
        )
    finally:
        reset_runtime_context(tokens)

    return {"status": "revoked", "token_id": clean_id}


@router.get("/mcp/servers")
async def list_servers():
    """List all configured MCP servers with status."""
    return {"servers": mcp_manager.get_config()}


@router.get("/mcp/host-status")
async def get_mcp_host_status(request: Request):
    """Return effective `seraph-mcp-host` sync health."""
    _require_authenticated_capability_operator(request)
    return mcp_manager.get_host_sync_status()


@router.get("/mcp/plugins-config")
async def get_plugins_config(request: Request):
    """Return the canonical redacted `seraph.plugins.yaml` configuration."""
    from src.tools.plugins_config import (
        compute_plugins_config_revision,
        load_plugins_yaml,
        redact_plugins_config,
    )

    _require_authenticated_capability_operator(request)
    cfg_path = _plugins_config_path()
    try:
        revision = compute_plugins_config_revision(cfg_path)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid seraph.plugins.yaml path: {exc}") from exc
    if not cfg_path.is_file():
        return {
            "exists": False,
            "path": str(cfg_path),
            "revision": revision,
            "config": None,
            "sync_status": mcp_manager.get_host_sync_status(),
        }
    try:
        cfg = load_plugins_yaml(cfg_path)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid seraph.plugins.yaml: {exc}") from exc
    return {
        "exists": True,
        "path": str(cfg_path),
        "revision": revision,
        "config": redact_plugins_config(cfg),
        "sync_status": mcp_manager.get_host_sync_status(),
    }


@router.post("/mcp/plugins-config/validate")
async def validate_plugins_config(req: PluginsConfigValidateRequest, request: Request):
    """Validate incoming `seraph.plugins.yaml` without writing disk."""
    from src.tools.plugins_config import (
        load_plugins_yaml,
        redact_plugins_config,
        validate_plugins_config_submission,
    )

    _require_authenticated_capability_operator(request)
    cfg_path = _plugins_config_path()
    if cfg_path.is_symlink() or (cfg_path.exists() and not cfg_path.is_file()):
        raise HTTPException(status_code=400, detail="seraph.plugins.yaml path must be a regular non-symlink file.")
    extra_warnings: list[str] = []
    existing_cfg = None
    if cfg_path.is_file():
        try:
            existing_cfg = load_plugins_yaml(cfg_path)
        except Exception:
            existing_cfg = None
            extra_warnings.append(
                "Existing seraph.plugins.yaml could not be parsed; redacted placeholders cannot be preserved."
            )
    resolved, issues, warnings = validate_plugins_config_submission(
        raw_yaml=req.raw_yaml,
        config_dict=req.config,
        existing_cfg=existing_cfg,
    )
    warnings = [*extra_warnings, *warnings]
    return {
        "valid": resolved is not None and not issues,
        "issues": issues,
        "warnings": warnings,
        "config": redact_plugins_config(resolved) if resolved is not None else None,
    }


@router.put("/mcp/plugins-config")
async def update_plugins_config(req: PluginsConfigUpdateRequest, request: Request):
    """Atomically save revision-checked `0600` `seraph.plugins.yaml` and resync when seam allows."""
    from config.settings import settings
    from src.tools.plugins_config import (
        McpHostClient,
        compute_plugins_config_revision,
        load_plugins_yaml,
        redact_plugins_config,
        validate_plugins_config_submission,
        write_plugins_yaml_atomic,
    )

    operator = _require_authenticated_capability_operator(request)
    cfg_path = _plugins_config_path()
    if cfg_path.is_symlink() or (cfg_path.exists() and not cfg_path.is_file()):
        raise HTTPException(status_code=400, detail="seraph.plugins.yaml path must be a regular non-symlink file.")

    def _locked_save() -> tuple[str, dict[str, Any]]:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = cfg_path.parent / f".{cfg_path.name}.lock"
        try:
            lock_fd = os.open(
                str(lock_path),
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError:
            return ("bad_path", {})
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            if cfg_path.is_symlink() or (cfg_path.exists() and not cfg_path.is_file()):
                return ("bad_path", {})
            try:
                current_revision = compute_plugins_config_revision(cfg_path)
            except (OSError, ValueError):
                return ("bad_path", {})
            if not hmac.compare_digest(req.expected_revision.encode("utf-8"), current_revision.encode("utf-8")):
                return (
                    "conflict",
                    {
                        "code": "plugins_config_revision_conflict",
                        "expected_revision": req.expected_revision,
                        "current_revision": current_revision,
                    },
                )
            extra_warnings: list[str] = []
            existing_cfg = None
            if cfg_path.is_file():
                try:
                    existing_cfg = load_plugins_yaml(cfg_path)
                except Exception:
                    existing_cfg = None
                    extra_warnings.append(
                        "Existing seraph.plugins.yaml could not be parsed; redacted placeholders cannot be preserved."
                    )
            resolved, issues, warnings = validate_plugins_config_submission(
                raw_yaml=req.raw_yaml,
                config_dict=req.config,
                existing_cfg=existing_cfg,
            )
            warnings = [*extra_warnings, *warnings]
            if resolved is None or issues:
                return ("invalid", {"issues": issues, "warnings": warnings})
            new_revision = write_plugins_yaml_atomic(cfg_path, resolved)
            return (
                "saved",
                {
                    "resolved": resolved,
                    "new_revision": new_revision,
                    "previous_revision": current_revision,
                    "warnings": warnings,
                },
            )
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    outcome, payload = await asyncio.to_thread(_locked_save)
    if outcome == "bad_path":
        raise HTTPException(status_code=400, detail="seraph.plugins.yaml path must be a regular non-symlink file.")
    if outcome == "conflict":
        raise HTTPException(status_code=409, detail=payload)
    if outcome == "invalid":
        raise HTTPException(status_code=400, detail=payload)

    resolved = payload["resolved"]
    new_revision = payload["new_revision"]
    current_revision = payload["previous_revision"]
    warnings = payload["warnings"]
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        await log_integration_event(
            integration_type="plugins_config",
            name="seraph.plugins.yaml",
            outcome="updated",
            details=redact_for_audit(
                {
                    "server_count": len(resolved.mcp_servers),
                    "server_names": sorted(resolved.mcp_servers.keys()),
                    "revision": new_revision,
                    "previous_revision": current_revision,
                }
            ),
        )
    finally:
        reset_runtime_context(tokens)

    sync_result: dict[str, object] | None = None
    if settings.mcp_host_url.strip():
        client = McpHostClient(settings.mcp_host_url, settings.mcp_host_token)
        sync_result = await mcp_manager.resync_mcp_host(client, reload_remote=True)

    return {
        "saved": True,
        "path": str(cfg_path),
        "revision": new_revision,
        "config": redact_plugins_config(resolved),
        "warnings": warnings,
        "sync_result": sync_result,
        "sync_status": mcp_manager.get_host_sync_status(),
    }


@router.post("/mcp/reload")
async def reload_mcp_host(request: Request):
    """Reload `seraph-mcp-host` from `seraph.plugins.yaml` and refresh tools."""
    from config.settings import settings
    from src.tools.plugins_config import McpHostClient, scrub_secret_text

    operator = _require_authenticated_capability_operator(request)
    if not settings.mcp_host_url.strip():
        return {"reloaded": False, "detail": "mcp_host_url is not configured", "servers": []}
    client = McpHostClient(settings.mcp_host_url, settings.mcp_host_token)
    result = await mcp_manager.resync_mcp_host(client, reload_remote=True)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        if not result.get("synced"):
            detail = scrub_secret_text(str(result.get("error") or "seraph-mcp-host reload failed"))
            outcome = "blocked" if result.get("state") == "seam_closed" else "failed"
            await log_integration_event(
                integration_type="mcp_host",
                name="reload",
                outcome=outcome,
                details={
                    "state": result.get("state"),
                    "error": detail,
                },
            )
            if result.get("state") == "seam_closed":
                raise HTTPException(status_code=503, detail=detail)
            raise HTTPException(status_code=502, detail=f"seraph-mcp-host reload failed: {detail}")
        servers_val = result.get("servers")
        await log_integration_event(
            integration_type="mcp_host",
            name="reload",
            outcome="succeeded",
            details={
                "state": result.get("state"),
                "server_count": len(servers_val) if isinstance(servers_val, list) else 0,
            },
        )
        return {"reloaded": True, "servers": result["servers"], "sync_status": mcp_manager.get_host_sync_status()}
    finally:
        reset_runtime_context(tokens)


@router.post("/mcp/servers/validate")
async def validate_server(req: AddServerRequest, request: Request):
    _require_authenticated_capability_operator(request)
    issues: list[str] = []
    warnings: list[str] = []
    url = (req.url or "").strip()
    if not req.name.strip():
        issues.append("Server name is required")
    if not url:
        issues.append("Server URL is required")
    parsed = urlparse(url) if url else None
    if parsed and parsed.scheme not in {"http", "https"}:
        issues.append("Server URL must use http or https")
    if parsed and not parsed.netloc:
        issues.append("Server URL must include a host")
    issues.extend(_validate_mcp_endpoint_url(url))
    if req.headers is not None:
        for key, value in req.headers.items():
            if not isinstance(key, str) or not key.strip():
                issues.append("Header names must be non-empty strings")
                break
            if not isinstance(value, str):
                issues.append("Header values must be strings")
                break
    issues.extend(_validate_header_credentials(req.headers))
    try:
        missing_vars, missing_vault_keys, _ = mcp_manager.inspect_headers(req.headers)
    except Exception as exc:
        issues.append(f"Credential inspection failed: {exc}")
        missing_vars = []
        missing_vault_keys = []
    if req.name in mcp_manager._config:
        warnings.append("Server already exists and will need update instead of create")
    if missing_vars:
        warnings.append("Environment variables are still required before the server can connect")
    if missing_vault_keys:
        warnings.append("Vault secrets are still required before the server can connect")
    return {
        "valid": not issues,
        "name": req.name.strip(),
        "url": url,
        "status": (
            "invalid"
            if issues
            else ("auth_required" if missing_vars or missing_vault_keys else "ready_to_test")
        ),
        "issues": issues,
        "warnings": warnings,
        "missing_env_vars": missing_vars,
        "missing_vault_keys": missing_vault_keys,
        "enabled": req.enabled,
        "description": req.description,
        "has_headers": bool(req.headers),
        "auth_hint": req.auth_hint,
        "existing": req.name in mcp_manager._config,
    }


@router.post("/mcp/servers", status_code=201)
async def add_server(req: AddServerRequest, request: Request):
    """Add a new MCP server."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        if req.name in mcp_manager._config:
            raise HTTPException(status_code=409, detail=f"Server '{req.name}' already exists")
        header_issues = _validate_header_credentials(req.headers)
        endpoint_issues = _validate_mcp_endpoint_url(req.url)
        validation_issues = [*header_issues, *endpoint_issues]
        if validation_issues:
            raise HTTPException(status_code=400, detail=" ".join(validation_issues))
        mcp_manager.add_server(
            name=req.name,
            url=req.url,
            description=req.description,
            enabled=req.enabled,
            headers=req.headers,
            auth_hint=req.auth_hint,
        )
        return {"status": "created", "name": req.name}
    finally:
        reset_runtime_context(tokens)


@router.put("/mcp/servers/{name}")
async def update_server(name: str, req: UpdateServerRequest, request: Request):
    """Update an MCP server (enable/disable, etc.)."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        config = mcp_manager._config.get(name)
        if isinstance(config, dict) and config.get("source") == "extension":
            raise HTTPException(status_code=409, detail=_packaged_server_detail(name, config, action="updates"))
        if isinstance(config, dict) and config.get("source") == "seraph_mcp_host":
            raise HTTPException(status_code=409, detail=_managed_host_server_detail(name, action="updates"))
        updates = req.model_dump(exclude_none=True)
        header_issues = _validate_header_credentials(
            updates.get("headers") if isinstance(updates.get("headers"), dict) else updates.get("headers")
        )
        endpoint_issues = _validate_mcp_endpoint_url(str(updates.get("url") or ""))
        validation_issues = [*header_issues, *endpoint_issues]
        if validation_issues:
            raise HTTPException(status_code=400, detail=" ".join(validation_issues))
        if not mcp_manager.update_server(name, **updates):
            raise HTTPException(status_code=404, detail=f"Server '{name}' not found")
        return {"status": "updated", "name": name}
    finally:
        reset_runtime_context(tokens)


@router.delete("/mcp/servers/{name}")
async def remove_server(name: str, request: Request):
    """Remove an MCP server from config."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        config = mcp_manager._config.get(name)
        if isinstance(config, dict) and config.get("source") == "extension":
            raise HTTPException(status_code=409, detail=_packaged_server_detail(name, config, action="removal"))
        if isinstance(config, dict) and config.get("source") == "seraph_mcp_host":
            raise HTTPException(status_code=409, detail=_managed_host_server_detail(name, action="removal"))
        if not mcp_manager.remove_server(name):
            raise HTTPException(status_code=404, detail=f"Server '{name}' not found")
        return {"status": "removed", "name": name}
    finally:
        reset_runtime_context(tokens)


@router.post("/mcp/servers/{name}/token")
async def set_server_token(name: str, req: SetTokenRequest, request: Request):
    """Set auth token for an MCP server. Reconnects if enabled."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        config = mcp_manager._config.get(name)
        if isinstance(config, dict) and config.get("source") == "extension":
            raise HTTPException(status_code=409, detail=_packaged_server_detail(name, config, action="token updates"))
        if isinstance(config, dict) and config.get("source") == "seraph_mcp_host":
            raise HTTPException(status_code=409, detail=_managed_host_server_detail(name, action="token updates"))
        if not mcp_manager.set_token(name, req.token):
            raise HTTPException(status_code=404, detail=f"Server '{name}' not found")
        configs = mcp_manager.get_config()
        entry = next((c for c in configs if c["name"] == name), None)
        return {"status": "updated", "server": entry}
    finally:
        reset_runtime_context(tokens)


@router.post("/mcp/servers/{name}/tools/{tool_name}/reallow")
async def reallow_drifted_tool(
    name: str,
    tool_name: str,
    req: ReallowDriftedToolRequest,
    request: Request,
    response: Response,
):
    """Explicitly re-pin a drifted MCP tool after operator review (#1553).

    Requires ``expected_current_digest`` matching the live discovered tool's
    canonical SHA-256 digest; fails closed with HTTP 409 on TOCTOU mismatch.
    """
    no_store = {"Cache-Control": "no-store"}
    response.headers["Cache-Control"] = "no-store"
    try:
        operator = _require_authenticated_capability_operator(request)
    except HTTPException as exc:
        merged_headers = {**(exc.headers or {}), **no_store}
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=merged_headers) from exc
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        config = mcp_manager._config.get(name)
        if isinstance(config, dict) and config.get("source") == "extension":
            raise HTTPException(
                status_code=409,
                detail=_packaged_server_detail(name, config, action="tool re-allow"),
                headers=no_store,
            )
        if isinstance(config, dict) and config.get("source") == "seraph_mcp_host":
            raise HTTPException(
                status_code=409,
                detail=_managed_host_server_detail(name, action="tool re-allow"),
                headers=no_store,
            )
        try:
            receipt = mcp_manager.reallow_drifted_tool(
                name,
                tool_name,
                expected_current_digest=req.expected_current_digest,
            )
        except MCPToolReallowConflict as exc:
            status_code = 404 if exc.code == "mcp_server_not_found" else 409
            raise HTTPException(
                status_code=status_code,
                detail={
                    "code": exc.code,
                    "server": exc.server_name,
                    "tool_name": exc.tool_name,
                    "current_digest": exc.current_digest,
                    "expected_digest": exc.expected_digest,
                    "message": str(exc),
                },
                headers=no_store,
            ) from exc
        return {
            "status": "reallowed",
            **receipt,
            "card": build_card(name, mcp_manager),
        }
    finally:
        reset_runtime_context(tokens)


@router.post("/mcp/servers/{name}/test")
async def test_server(name: str, request: Request):
    """Test connection to an MCP server. Connects, lists tools, disconnects."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        config = mcp_manager._config.get(name)
        if not config:
            raise HTTPException(status_code=404, detail=f"Server '{name}' not found")
        if config.get("source") == "extension":
            raise HTTPException(status_code=409, detail=_packaged_server_detail(name, config, action="tests"))
        if config.get("source") == "seraph_mcp_host":
            raise HTTPException(status_code=409, detail=_managed_host_server_detail(name, action="tests"))
        url = config["url"]
        endpoint_issues = _validate_mcp_endpoint_url(str(url))
        if endpoint_issues:
            await log_integration_event(
                integration_type="mcp_test",
                name=name,
                outcome="blocked",
                details={
                    "url": url,
                    "status": "site_policy_blocked",
                    "issues": endpoint_issues,
                },
            )
            raise HTTPException(status_code=400, detail=" ".join(endpoint_issues))

        raw_headers = config.get("headers")
        try:
            resolved_headers, missing_vars, missing_vault_keys, credential_sources = mcp_manager.resolve_headers(raw_headers)
        except Exception as exc:
            await log_integration_event(
                integration_type="mcp_test",
                name=name,
                outcome="auth_required",
                details=redact_for_audit({
                    "url": url,
                    "status": "credential_resolution_failed",
                    "error": str(exc),
                }),
            )
            return {
                "status": "auth_required",
                "message": f"Credential resolution failed: {exc}",
                "missing_env_vars": [],
                "missing_vault_keys": [],
            }
        if missing_vars or missing_vault_keys:
            message_parts: list[str] = []
            if missing_vars:
                message_parts.append(f"Missing environment variables: {', '.join(missing_vars)}")
            if missing_vault_keys:
                message_parts.append(f"Missing vault secrets: {', '.join(missing_vault_keys)}")
            await log_integration_event(
                integration_type="mcp_test",
                name=name,
                outcome="auth_required",
                details={
                    "url": url,
                    "missing_env_vars": missing_vars,
                    "missing_vault_keys": missing_vault_keys,
                    "credential_sources": credential_sources,
                },
            )
            return {
                "status": "auth_required",
                "message": "; ".join(message_parts),
                "missing_env_vars": missing_vars,
                "missing_vault_keys": missing_vault_keys,
            }

        # #1331 admission: the last step before the probe contacts the server
        # (outside the probe's own failure handling, so it answers the typed 503).
        # Defence in depth: the seam middleware already gates this route, but the
        # seam may close while the handler resolves credentials.
        from src.runtime_plugins.external_adapters import require_http
        require_http()
        client: ManagedMCPClient | None = None
        try:
            params: dict = {"url": url, "transport": "streamable-http"}
            if resolved_headers:
                params["headers"] = resolved_headers
            client = ManagedMCPClient(params, structured_output=False)
            tools = client.get_tools()
            tool_names = [t.name for t in tools]
            await log_integration_event(
                integration_type="mcp_test",
                name=name,
                outcome="succeeded",
                details={
                    "url": url,
                    "tool_count": len(tools),
                    "tool_names": tool_names,
                    "used_headers": bool(resolved_headers),
                    "credential_sources": credential_sources,
                },
            )
            return {"status": "ok", "tool_count": len(tools), "tools": tool_names}
        except Exception as e:
            exc_str = str(e).lower()
            if any(kw in exc_str for kw in ("401", "403", "unauthorized", "forbidden")):
                await log_integration_event(
                    integration_type="mcp_test",
                    name=name,
                    outcome="failed",
                    details=redact_for_audit({
                        "url": url,
                        "status": "auth_failed",
                        "error": str(e),
                    }),
                )
                return {"status": "auth_failed", "message": f"Authentication failed: {e}"}
            await log_integration_event(
                integration_type="mcp_test",
                name=name,
                outcome="failed",
                details=redact_for_audit({
                    "url": url,
                    "status": "connection_failed",
                    "error": str(e),
                }),
            )
            raise HTTPException(status_code=502, detail=f"Connection failed: {e}")
        finally:
            # #1026: a probe that failed after connecting still closes its client (as
            # api/extensions.py does); a disconnect failure never replaces the result.
            if client is not None:
                try:
                    client.disconnect()
                except Exception:
                    pass
    finally:
        reset_runtime_context(tokens)
