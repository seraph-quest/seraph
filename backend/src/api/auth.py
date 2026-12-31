import asyncio
from sqlalchemy.exc import SQLAlchemyError
from fastapi import APIRouter, HTTPException, Request, Response
from datetime import datetime, timezone
import ipaddress
from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.auth.service import (
    AUTH_MODE_LOCAL_NO_LOGIN,
    AuthFailure,
    auth_enabled,
    consume_login_attempt,
    create_session,
    local_no_login_active,
    reset_login_throttle_for_tests,
    revoke_session,
    verify_secret,
    write_local_auth_secret_hash,
)

router = APIRouter()

def _reset_login_throttle_for_tests() -> None:
    """Test hook: the auth owner (#1587) holds the attempt window."""
    reset_login_throttle_for_tests()


def _trusted_proxy_ips() -> set[str]:
    return {value.strip() for value in settings.operator_auth_trusted_proxy_ips.split(",") if value.strip()}


def _login_source(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded and peer in _trusted_proxy_ips():
        candidate = forwarded.split(",", 1)[0].strip()
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            return peer
    return peer


def _consume_login_attempt(source: str) -> None:
    """The transport edge answers a full window with its own typed 429."""
    if not consume_login_attempt(source):
        raise HTTPException(status_code=429, detail={"code": "login_rate_limited"})


def _require_configured() -> None:
    if local_no_login_active():
        # Local single-operator mode has no credential to log in with, refresh
        # or sign out of; the stable local root is the only operator.
        raise HTTPException(status_code=409, detail={"code": "local_no_login_active"})
    if not auth_enabled():
        raise HTTPException(status_code=503, detail={"code": "auth_not_configured"})


def _reject_local_no_login_credential_change() -> None:
    """Ownership credentials protect password roots across logins.

    The local root is already stable across restarts, so enrolling device
    proofs, rotating recovery codes or revoking the identity from the
    no-login cockpit is refused rather than leaving the mode without a root.
    """
    if local_no_login_active():
        raise HTTPException(status_code=409, detail={"code": "local_no_login_active"})


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str
    recovery_code: str | None = Field(default=None, min_length=32, max_length=128)
    start_new_scope: bool = False


class BootstrapLocalSecretRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=12, max_length=1024)


_BOOTSTRAP_PROXY_HEADERS: tuple[str, ...] = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-real-ip",
    "via",
    "true-client-ip",
    "cf-connecting-ip",
    "tailscale-user-login",
    "tailscale-funnel-request",
)


def _is_strict_loopback_peer(host: str | None) -> bool:
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host.strip())
    except ValueError:
        return False
    return str(addr) in {"127.0.0.1", "::1"}


def _continuity_cookie_name():
    return settings.operator_auth_cookie_name + "_continuity"


def _set_continuity_cookie(response, token):
    from src.auth.ownership import CONTINUITY_MAX_AGE
    response.set_cookie(_continuity_cookie_name(), token, httponly=True,
                        secure=settings.operator_auth_cookie_secure, samesite="strict",
                        path="/", max_age=CONTINUITY_MAX_AGE)
    response.headers["Cache-Control"] = "no-store"


def _remaining_cookie_age(absolute_expires_at: datetime) -> int:
    """Keep the browser cookie no longer-lived than server authority."""
    from src.utils.clock import get_clock

    expiry = absolute_expires_at
    if expiry.tzinfo is None or expiry.utcoffset() is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    remaining = (expiry.astimezone(timezone.utc) - get_clock().now(timezone.utc)).total_seconds()
    return max(0, int(remaining))


def _set_cookie(response: Response, token: str, *, absolute_expires_at: datetime) -> None:
    response.set_cookie(
        settings.operator_auth_cookie_name,
        token,
        httponly=True,
        secure=settings.operator_auth_cookie_secure,
        samesite="strict",
        path="/",
        max_age=_remaining_cookie_age(absolute_expires_at),
    )


def _operator_payload(operator) -> dict:
    """Return the additive, non-sensitive operator session contract."""
    return {
        "authenticated": True,
        "principal_id": operator.principal.principal_id,
        "session_id": operator.session_id,
        "idle_expires_at": operator.idle_expires_at,
        "absolute_expires_at": operator.absolute_expires_at,
        "ownership_continuity": operator.ownership_continuity,
        "ownership_recovery_action": operator.ownership_recovery_action,
        "operator_identity_id": operator.operator_identity_id,
    }


@router.post("/bootstrap-local-secret")
async def bootstrap_local_secret(
    payload: BootstrapLocalSecretRequest,
    response: Response,
    request: Request,
):
    """Fail-closed first-run local password bootstrap on direct loopback only."""
    if local_no_login_active():
        raise HTTPException(status_code=409, detail={"code": "local_no_login_active"})
    if auth_enabled():
        raise HTTPException(status_code=409, detail={"code": "auth_already_configured"})
    peer_host = request.client.host if request.client else None
    has_proxy_header = any(header in request.headers for header in _BOOTSTRAP_PROXY_HEADERS)
    is_cross_site = request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site"
    if not _is_strict_loopback_peer(peer_host) or has_proxy_header or is_cross_site:
        raise HTTPException(status_code=403, detail={"code": "bootstrap_loopback_only"})
    try:
        await asyncio.to_thread(write_local_auth_secret_hash, payload.password)
    except AuthFailure as exc:
        if exc.code == "auth_already_configured":
            status = 409
        elif exc.code == "bootstrap_busy":
            status = 429
        else:
            status = 500
        raise HTTPException(status_code=status, detail={"code": exc.code}) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail={"code": "bootstrap_storage_unavailable"}) from exc
    try:
        token, operator = await create_session()
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ownership_storage_unavailable",
                "message": "Your password was saved. Please sign in once storage is available.",
            },
        ) from exc
    except AuthFailure as exc:
        raise HTTPException(
            status_code=500,
            detail={
                "code": exc.code,
                "message": "Your password was saved, but starting the session failed. Please sign in.",
            },
        ) from exc
    if operator._continuity_token:
        _set_continuity_cookie(response, operator._continuity_token)
    _set_cookie(response, token, absolute_expires_at=operator.absolute_expires_at)
    response.headers["Cache-Control"] = "no-store"
    return _operator_payload(operator)


@router.post("/login")
async def login(payload: LoginRequest, response: Response, request: Request):
    _require_configured()
    _consume_login_attempt(_login_source(request))
    if not await verify_secret(payload.password):
        raise HTTPException(status_code=401, detail={"code": "invalid_credentials"})
    if payload.start_new_scope and payload.recovery_code:
        raise HTTPException(status_code=400, detail={"code": "ownership_proof_invalid"})
    try:
        token, operator = await create_session(
            continuity_token=None if payload.recovery_code or payload.start_new_scope else request.cookies.get(_continuity_cookie_name()),
            recovery_code=payload.recovery_code,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable"}) from exc
    except AuthFailure as exc:
        raise HTTPException(status_code=401, detail={"code": exc.code}) from exc
    if operator._continuity_token:
        _set_continuity_cookie(response, operator._continuity_token)
    elif payload.start_new_scope:
        response.delete_cookie(_continuity_cookie_name(), path="/", secure=settings.operator_auth_cookie_secure, httponly=True, samesite="strict")
    _set_cookie(response, token, absolute_expires_at=operator.absolute_expires_at)
    return _operator_payload(operator)


@router.get("/session")
async def session(request: Request):
    if local_no_login_active():
        # Additive fields only in this mode, so the password contract is
        # unchanged.  The cockpit shows a "No login (local only)" badge.
        return {
            **_operator_payload(request.state.operator),
            "auth_mode": AUTH_MODE_LOCAL_NO_LOGIN,
            "local_no_login": True,
        }
    _require_configured()
    operator = request.state.operator
    return _operator_payload(operator)


@router.post("/refresh")
async def refresh(request: Request, response: Response):
    _require_configured()
    operator = request.state.operator
    try:
        token, replacement = await create_session(
            replace_session_id=operator.session_id,
            expected_token_hash=operator._token_hash,
        )
    except AuthFailure as exc:
        # A second request can pass the middleware with the same old cookie
        # just before the first request wins the private hash CAS.  Keep that
        # bounded race an ordinary authenticated denial so the cockpit can
        # reconcile its current cookie instead of receiving a 500.
        if exc.code in {"authentication_required", "session_revoked", "session_expired"}:
            raise HTTPException(status_code=401, detail={"code": exc.code}) from exc
        raise HTTPException(status_code=503, detail={"code": "session_unavailable"}) from exc
    except Exception as exc:
        # A database or transaction failure must remain a bounded auth denial;
        # never turn it into a successful refresh or expose backend details.
        raise HTTPException(status_code=503, detail={"code": "session_unavailable"}) from exc
    _set_cookie(response, token, absolute_expires_at=replacement.absolute_expires_at)
    return _operator_payload(replacement)


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response):
    _require_configured()
    await revoke_session(request.state.operator.session_id)
    response.delete_cookie(settings.operator_auth_cookie_name, path="/", secure=settings.operator_auth_cookie_secure, httponly=True, samesite="strict")


def _ownership_error(exc):
    status = 401 if exc.code in {"session_revoked", "session_expired"} else 409
    if exc.code in {"ownership_proof_required", "legacy_ownership_unproved"}:
        status = 403
    if exc.code == "recovery_record_unavailable":
        status = 404
    return HTTPException(status_code=status, detail={"code": exc.code})


@router.get("/ownership/recovery")
async def ownership_inventory(request: Request):
    from src.auth.ownership import inventory
    try:
        return await inventory(request.state.operator)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc


@router.post("/ownership/enroll")
async def ownership_enroll(request: Request, response: Response):
    _reject_local_no_login_credential_change()
    from src.auth.ownership import enroll
    _consume_login_attempt("ownership:" + _login_source(request))
    try:
        identity_id, token, code = await enroll(request.state.operator)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc
    _set_continuity_cookie(response, token)
    return {"operator_identity_id": identity_id, "recovery_code": code,
            "scope": "current_authenticated_root_only", "restores_execution_authority": False}


@router.post("/ownership/recovery-code")
async def ownership_recovery_code(request: Request, response: Response):
    _reject_local_no_login_credential_change()
    from src.auth.ownership import replace_recovery_code
    _consume_login_attempt("ownership:" + _login_source(request))
    try:
        code = await replace_recovery_code(request.state.operator)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc
    response.headers["Cache-Control"] = "no-store"
    return {"recovery_code": code, "one_time_redemption": True}


@router.post("/ownership/forget-device", status_code=204)
async def ownership_forget_device(request: Request, response: Response):
    _reject_local_no_login_credential_change()
    from src.auth.ownership import forget_device
    try:
        await forget_device(request.state.operator, request.cookies.get(_continuity_cookie_name()))
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc
    response.delete_cookie(_continuity_cookie_name(), path="/", secure=settings.operator_auth_cookie_secure, httponly=True, samesite="strict")


@router.post("/ownership/revoke", status_code=204)
async def ownership_revoke(request: Request, response: Response):
    _reject_local_no_login_credential_change()
    from src.auth.ownership import revoke_identity
    try:
        await revoke_identity(request.state.operator)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc
    response.delete_cookie(_continuity_cookie_name(), path="/", secure=settings.operator_auth_cookie_secure, httponly=True, samesite="strict")
    response.delete_cookie(settings.operator_auth_cookie_name, path="/", secure=settings.operator_auth_cookie_secure, httponly=True, samesite="strict")


from src.auth.ownership import RecoveryRequest, RecoveryConfirmRequest


@router.post("/ownership/recovery/preview")
async def ownership_preview(payload: RecoveryRequest, request: Request):
    from src.auth.ownership import preview
    try:
        return await preview(request.state.operator, payload)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc


@router.post("/ownership/recovery/confirm")
async def ownership_confirm(payload: RecoveryConfirmRequest, request: Request):
    from src.auth.ownership import confirm
    try:
        return await confirm(request.state.operator, payload)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc


@router.post("/ownership/recovery/{journal_id}/rollback")
async def ownership_rollback(journal_id: str, request: Request):
    from src.auth.ownership import rollback
    try:
        return await rollback(request.state.operator, journal_id)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc


@router.post("/ownership/recovery/{journal_id}/fresh-work")
async def ownership_fresh_work(journal_id: str, request: Request):
    from src.auth.ownership import fresh_work
    try:
        return await fresh_work(request.state.operator, journal_id)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "ownership_storage_unavailable", "recovery_action": "retry_and_read_journal"}) from exc
    except AuthFailure as exc:
        raise _ownership_error(exc) from exc
