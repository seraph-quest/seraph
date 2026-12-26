"""Structured browser-session runtime tool and approval-gated interactive actions."""

from __future__ import annotations

import hashlib
import uuid

from smolagents import tool

from config.settings import settings
from src.approval.runtime import get_current_session_id
from src.audit.runtime import log_integration_event_sync, log_integration_timeout_event_sync
from src.browser.dedicated_profile import (
    BrowserApprovalActionKind,
    EXACT_APPROVAL_REQUIRED_ACTIONS,
    _normalize_origin_for_digest,
    compute_browser_action_payload_digest,
)
from src.browser.live_runtime import (
    LiveBrowserAction,
    LiveBrowserError,
    LiveBrowserErrorCode,
    live_browser_runtime,
)
from src.browser.sessions import browser_session_runtime
from src.extensions.browser_providers import list_browser_provider_inventory, select_active_browser_provider
from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
from src.extensions.state import connector_enabled_overrides, load_extension_state_payload
from src.tools.browser_tool import (
    _audit_seam_block,
    _browser_details,
    _seam_admitted,
    browse_webpage,
    browser_call_admission,
    redact_browser_error,
)

_SUPPORTED_CAPTURES = frozenset({"extract", "html", "screenshot", "interactive"})
_SEAM_ADMITTED_SESSION_ACTIONS = frozenset({"open", "navigate", "snapshot", "wait", "scroll"})


def _resolve_browser_provider(requested_name: str = "") -> tuple[dict[str, str], str | None]:
    requested = requested_name.strip()
    state_payload = load_extension_state_payload()
    state_by_id = state_payload.get("extensions")
    snapshot = ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()
    provider = select_active_browser_provider(
        snapshot.list_contributions("browser_providers"),
        state_by_id=state_by_id if isinstance(state_by_id, dict) else None,
        enabled_overrides=connector_enabled_overrides(state_by_id if isinstance(state_by_id, dict) else None),
        requested_name=requested or None,
    )
    if provider is None:
        if requested:
            return {}, f"Error: Browser provider '{requested}' is not enabled and configured."
        return {
            "provider_name": "local-browser",
            "provider_kind": "local",
            "execution_mode": "local_runtime",
        }, None
    execution_mode = "remote_provider" if provider.provider_kind != "local" else "local_runtime"
    if provider.provider_kind != "local":
        execution_mode = "local_fallback"
    return {
        "provider_name": provider.name,
        "provider_kind": provider.provider_kind,
        "execution_mode": execution_mode,
    }, None


def _browser_capture_failed(content: str) -> bool:
    return str(content or "").startswith("Error:")


def _browser_capture_error(content: object) -> str:
    return redact_browser_error(content)


def _ensure_not_quarantined(session_payload: dict[str, object], session_id: str) -> str | None:
    if session_payload.get("status") == "quarantined":
        return f"Error: Browser session '{session_id}' is quarantined."
    return None


def _session_mutation_error(payload: dict[str, object] | None, session_id: str) -> str | None:
    if payload is None:
        return f"Error: Browser session '{session_id}' was not found."
    err = payload.get("error")
    if err:
        return f"Error: Browser session '{session_id}' rejected update ({err})."
    return None


def _require_owner_session_id() -> str | None:
    session_id = get_current_session_id()
    if not session_id:
        return None
    return session_id


def _check_unwrapped_seam(url: str, action: str) -> str | None:
    if _seam_admitted():
        return None
    from src.runtime_plugins.browser_seam import browser_seam

    block = browser_seam.evaluate()
    if block is not None:
        _audit_seam_block(block.reason, _browser_details(url, action))
        return f"Error: browser capability is unavailable ({block.reason})."
    return None


def _log_live_outcome(
    *,
    action: str,
    url: str,
    outcome: str,
    error_code: str = "",
    extra: dict[str, object] | None = None,
) -> None:
    details = _browser_details(url, action)
    if error_code:
        details["error"] = error_code
    if extra:
        details.update(extra)
    if error_code == LiveBrowserErrorCode.TIMEOUT.value:
        log_integration_timeout_event_sync(
            integration_type="browser",
            name="playwright",
            details={**details, "timeout_seconds": settings.browser_timeout},
        )
        return
    log_integration_event_sync(
        integration_type="browser",
        name="playwright",
        outcome=outcome,
        details=details,
    )


def _handle_live_error(exc: LiveBrowserError, *, action: str, url: str) -> str:
    outcome = "blocked" if exc.code in {
        LiveBrowserErrorCode.SITE_POLICY_BLOCKED,
        LiveBrowserErrorCode.FILE_UPLOAD_BLOCKED,
        LiveBrowserErrorCode.STALE_SNAPSHOT,
    } else "failed"
    _log_live_outcome(action=action, url=url, outcome=outcome, error_code=exc.code.value)
    return redact_browser_error(exc.message)


def _value_digest_fields(value: str) -> tuple[str, int]:
    raw = value.encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _browser_provider_inventory() -> list[dict[str, object]]:
    state_payload = load_extension_state_payload()
    state_by_id = state_payload.get("extensions")
    snapshot = ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()
    inventory = list_browser_provider_inventory(
        snapshot.list_contributions("browser_providers"),
        state_by_id=state_by_id if isinstance(state_by_id, dict) else None,
        enabled_overrides=connector_enabled_overrides(state_by_id if isinstance(state_by_id, dict) else None),
    )
    return [
        {
            "name": item.name,
            "provider_kind": item.provider_kind,
            "enabled": item.enabled,
            "configured": item.configured,
            "selected": item.selected,
            "execution_mode": item.execution_mode,
            "runtime_state": item.runtime_state,
            "config_keys": list(item.config_keys),
            "requires_network": item.requires_network,
            "requires_daemon": item.requires_daemon,
            "capabilities": list(item.capabilities),
            "description": item.description,
        }
        for item in inventory
    ]


def _render_provider_inventory() -> str:
    inventory = _browser_provider_inventory()
    if not inventory:
        return (
            "- local-browser · local · ready · local_runtime · selected\n"
            "  Built-in local browser runtime. Remote providers are not configured."
        )
    lines: list[str] = []
    for item in inventory:
        state_bits = [
            str(item["runtime_state"]),
            str(item["execution_mode"]),
        ]
        if item["selected"]:
            state_bits.append("selected")
        elif item["enabled"]:
            state_bits.append("enabled")
        else:
            state_bits.append("disabled")
        lines.append(
            f"- {item['name']} · {item['provider_kind']} · {' · '.join(state_bits)}"
        )
        description = str(item.get("description") or "").strip()
        if description:
            lines.append(f"  {description}")
    return "\n".join(lines)


def _render_session_list(owner_session_id: str) -> str:
    sessions = browser_session_runtime.list_sessions(owner_session_id=owner_session_id)
    if not sessions:
        return "No browser sessions are open."
    lines = []
    for item in sessions:
        sid = str(item["session_id"])
        live_tag = " · live" if live_browser_runtime.has_session(owner_session_id=owner_session_id, session_id=sid) else ""
        lines.append(
            f"- {sid} · {item['provider_name']} ({item['provider_kind']}) · "
            f"{item['url']} · {item['snapshot_count']} snapshots · mode={item['execution_mode']}{live_tag}"
        )
    return "\n".join(lines)


@tool
def browser_session(
    action: str = "list",
    url: str = "",
    session_id: str = "",
    ref: str = "",
    provider: str = "",
    capture: str = "extract",
    live: bool = False,
    timeout_ms: int = 1000,
    direction: str = "down",
    amount: int = 600,
) -> str:
    """Manage structured browser sessions, live navigation, and interactive page snapshots.

    Args:
        action: One of providers, open, navigate, list, read, snapshot, wait, scroll, or close.
        url: URL for open or navigate.
        session_id: Session id for navigate, read, snapshot, wait, scroll, or close.
        ref: Snapshot reference for read, or interactive element ref for wait/scroll.
        provider: Optional browser provider name.
        capture: extract, html, screenshot, or interactive.
        live: When True on open, keep a persistent Playwright page handle across calls.
        timeout_ms: Wait duration/timeout in ms (1..10000) for wait.
        direction: Scroll direction (down, up, top, bottom) for scroll.
        amount: Scroll pixel delta (1..4000) for scroll.
    """
    normalized_action = action.strip().lower()
    normalized_capture = capture.strip().lower()
    if normalized_capture not in _SUPPORTED_CAPTURES:
        return "Error: capture must be 'extract', 'html', 'screenshot', or 'interactive'."

    owner_session_id = _require_owner_session_id()
    if owner_session_id is None:
        return "Error: browser_session requires an active session."

    if normalized_action == "providers":
        return _render_provider_inventory()

    if normalized_action == "list":
        return _render_session_list(owner_session_id)

    provider_info, provider_error = _resolve_browser_provider(provider)
    if provider_error:
        return provider_error

    if normalized_action == "open":
        target_url = url.strip()
        if not target_url:
            return "Error: browser_session open requires a URL."
        use_live = live or normalized_capture == "interactive"
        if use_live:
            seam_err = _check_unwrapped_seam(target_url, "open")
            if seam_err:
                return seam_err
            new_session_id = f"bs-{uuid.uuid4().hex[:10]}"
            try:
                snap = live_browser_runtime.open_session(
                    owner_session_id=owner_session_id,
                    session_id=new_session_id,
                    url=target_url,
                    capture=normalized_capture,
                )
            except LiveBrowserError as exc:
                return _handle_live_error(exc, action="open", url=target_url)
            try:
                payload = browser_session_runtime.open_session(
                    owner_session_id=owner_session_id,
                    session_id=new_session_id,
                    url=snap.url,
                    provider_name=provider_info["provider_name"],
                    provider_kind=provider_info["provider_kind"],
                    execution_mode=provider_info["execution_mode"],
                    capture=normalized_capture,
                    content=snap.content,
                )
            except BaseException:
                try:
                    live_browser_runtime.close_session(owner_session_id=owner_session_id, session_id=new_session_id)
                except Exception:
                    pass
                raise
            _log_live_outcome(action="open", url=snap.url, outcome="succeeded")
            fallback_note = (
                f" Remote provider '{provider_info['provider_name']}' is staged; this session used the local browser runtime as the current execution mode."
                if provider_info["execution_mode"] == "local_fallback"
                else ""
            )
            rev_note = f" Revision: {snap.revision}." if snap.revision else ""
            return (
                f"Opened browser session {payload['session_id']} using {provider_info['provider_name']} "
                f"({provider_info['provider_kind']}). Latest ref: {payload['latest_ref']}.{rev_note}{fallback_note}\n\n"
                f"{payload['content']}"
            )

        content = browse_webpage(target_url, action=normalized_capture)
        if _browser_capture_failed(content):
            return _browser_capture_error(content)
        payload = browser_session_runtime.open_session(
            owner_session_id=owner_session_id,
            url=target_url,
            provider_name=provider_info["provider_name"],
            provider_kind=provider_info["provider_kind"],
            execution_mode=provider_info["execution_mode"],
            capture=normalized_capture,
            content=content,
        )
        fallback_note = (
            f" Remote provider '{provider_info['provider_name']}' is staged; this session used the local browser runtime as the current execution mode."
            if provider_info["execution_mode"] == "local_fallback"
            else ""
        )
        return (
            f"Opened browser session {payload['session_id']} using {provider_info['provider_name']} "
            f"({provider_info['provider_kind']}). Latest ref: {payload['latest_ref']}.{fallback_note}\n\n"
            f"{payload['content']}"
        )

    if normalized_action == "navigate":
        sid = session_id.strip()
        target_url = url.strip()
        if not sid or not target_url:
            return "Error: browser_session navigate requires session_id and url."
        seam_err = _check_unwrapped_seam(target_url, "navigate")
        if seam_err:
            return seam_err
        session_payload = browser_session_runtime.get_session(sid, owner_session_id=owner_session_id)
        if session_payload is None:
            return f"Error: Browser session '{sid}' was not found."
        quarantined_err = _ensure_not_quarantined(session_payload, sid)
        if quarantined_err:
            return quarantined_err
        nav_capture = normalized_capture
        if not live_browser_runtime.has_session(owner_session_id=owner_session_id, session_id=sid):
            return f"Error: Browser session '{sid}' is not a live interactive session. Open with capture='interactive' or live=True."
        try:
            snap = live_browser_runtime.navigate(
                owner_session_id=owner_session_id,
                session_id=sid,
                url=target_url,
                capture=nav_capture,
            )
        except LiveBrowserError as exc:
            return _handle_live_error(exc, action="navigate", url=target_url)
        payload: dict[str, object] | None = browser_session_runtime.navigate_session(
            owner_session_id=owner_session_id,
            session_id=sid,
            url=snap.url,
            capture=nav_capture,
            content=snap.content,
        )
        mutation_err = _session_mutation_error(payload, sid)
        if mutation_err:
            return mutation_err
        assert payload is not None
        _log_live_outcome(action="navigate", url=snap.url, outcome="succeeded")
        rev_note = f" Revision: {snap.revision}." if snap.revision else ""
        return f"Navigated session {sid}. Latest ref: {payload['latest_ref']}.{rev_note}\n\n{payload['content']}"

    if normalized_action == "snapshot":
        sid = session_id.strip()
        if not sid:
            return "Error: browser_session snapshot requires a session_id."
        session_payload = browser_session_runtime.get_session(sid, owner_session_id=owner_session_id)
        if session_payload is None:
            return f"Error: Browser session '{sid}' was not found."
        if session_payload.get("replayable") is False:
            return (
                "Error: Browser session replay is unavailable after reload because "
                "the private execution target was not persisted."
            )
        if live_browser_runtime.has_session(owner_session_id=owner_session_id, session_id=sid):
            quarantined_err = _ensure_not_quarantined(session_payload, sid)
            if quarantined_err:
                return quarantined_err
            seam_err = _check_unwrapped_seam(str(session_payload.get("url") or ""), "snapshot")
            if seam_err:
                return seam_err
            try:
                snap = live_browser_runtime.snapshot(
                    owner_session_id=owner_session_id,
                    session_id=sid,
                    capture=normalized_capture,
                )
            except LiveBrowserError as exc:
                return _handle_live_error(exc, action="snapshot", url=str(session_payload.get("url") or ""))
            snap_payload: dict[str, object] | None = browser_session_runtime.snapshot_session(
                owner_session_id=owner_session_id,
                session_id=sid,
                capture=normalized_capture,
                content=snap.content,
            )
            mutation_err = _session_mutation_error(snap_payload, sid)
            if mutation_err:
                return mutation_err
            assert snap_payload is not None
            _log_live_outcome(action="snapshot", url=snap.url, outcome="succeeded")
            rev_note = f" Revision: {snap.revision}." if snap.revision else ""
            return f"Captured snapshot {snap_payload['latest_ref']} for session {sid}.{rev_note}\n\n{snap_payload['content']}"

        if normalized_capture == "interactive":
            return f"Error: Browser session '{sid}' is not a live interactive session. Open with capture='interactive' or live=True."
        capture_url = browser_session_runtime.get_session_capture_url(sid, owner_session_id=owner_session_id)
        if capture_url is None:
            return f"Error: Browser session '{sid}' was not found."
        content = browse_webpage(capture_url, action=normalized_capture)
        if _browser_capture_failed(content):
            return _browser_capture_error(content)
        snap_payload = browser_session_runtime.snapshot_session(
            owner_session_id=owner_session_id,
            session_id=sid,
            capture=normalized_capture,
            content=content,
        )
        assert snap_payload is not None
        return f"Captured snapshot {snap_payload['latest_ref']} for session {sid}.\n\n{snap_payload['content']}"

    if normalized_action == "wait":
        sid = session_id.strip()
        if not sid:
            return "Error: browser_session wait requires a session_id."
        session_payload = browser_session_runtime.get_session(sid, owner_session_id=owner_session_id)
        if session_payload is None:
            return f"Error: Browser session '{sid}' was not found."
        quarantined_err = _ensure_not_quarantined(session_payload, sid)
        if quarantined_err:
            return quarantined_err
        seam_err = _check_unwrapped_seam(str(session_payload.get("url") or ""), "wait")
        if seam_err:
            return seam_err
        try:
            snap = live_browser_runtime.wait(
                owner_session_id=owner_session_id,
                session_id=sid,
                ref=ref.strip(),
                timeout_ms=timeout_ms,
            )
        except LiveBrowserError as exc:
            return _handle_live_error(exc, action="wait", url=str(session_payload.get("url") or ""))
        wait_payload = browser_session_runtime.record_live_action(
            owner_session_id=owner_session_id,
            session_id=sid,
            action="wait",
            url=snap.url,
            content=snap.content,
            ref_target=ref.strip(),
        )
        mutation_err = _session_mutation_error(wait_payload, sid)
        if mutation_err:
            return mutation_err
        assert wait_payload is not None
        _log_live_outcome(action="wait", url=snap.url, outcome="succeeded")
        return f"Waited in session {sid}. Latest ref: {wait_payload['latest_ref']}. Revision: {snap.revision}.\n\n{wait_payload['content']}"

    if normalized_action == "scroll":
        sid = session_id.strip()
        if not sid:
            return "Error: browser_session scroll requires a session_id."
        session_payload = browser_session_runtime.get_session(sid, owner_session_id=owner_session_id)
        if session_payload is None:
            return f"Error: Browser session '{sid}' was not found."
        quarantined_err = _ensure_not_quarantined(session_payload, sid)
        if quarantined_err:
            return quarantined_err
        seam_err = _check_unwrapped_seam(str(session_payload.get("url") or ""), "scroll")
        if seam_err:
            return seam_err
        try:
            snap = live_browser_runtime.scroll(
                owner_session_id=owner_session_id,
                session_id=sid,
                direction=direction,
                amount=amount,
                ref=ref.strip(),
            )
        except LiveBrowserError as exc:
            return _handle_live_error(exc, action="scroll", url=str(session_payload.get("url") or ""))
        scroll_payload = browser_session_runtime.record_live_action(
            owner_session_id=owner_session_id,
            session_id=sid,
            action="scroll",
            url=snap.url,
            content=snap.content,
            ref_target=ref.strip(),
        )
        mutation_err = _session_mutation_error(scroll_payload, sid)
        if mutation_err:
            return mutation_err
        assert scroll_payload is not None
        _log_live_outcome(action="scroll", url=snap.url, outcome="succeeded")
        return f"Scrolled session {sid}. Latest ref: {scroll_payload['latest_ref']}. Revision: {snap.revision}.\n\n{scroll_payload['content']}"

    if normalized_action == "read":
        if ref.strip():
            ref_item = browser_session_runtime.read_ref(ref.strip(), owner_session_id=owner_session_id)
            if ref_item is None:
                return f"Error: Browser ref '{ref}' was not found."
            return (
                f"{ref_item['ref']} · {ref_item['provider_name']} ({ref_item['provider_kind']}) · "
                f"mode={ref_item['execution_mode']} · "
                f"{ref_item['url']}\n\n{ref_item['content']}"
            )
        if session_id.strip():
            read_session = browser_session_runtime.get_session(session_id.strip(), owner_session_id=owner_session_id)
            if read_session is None:
                return f"Error: Browser session '{session_id}' was not found."
            snapshots = read_session.get("snapshots")
            latest_ref = snapshots[-1]["ref"] if isinstance(snapshots, list) and snapshots and isinstance(snapshots[-1], dict) else ""
            if latest_ref:
                ref_payload = browser_session_runtime.read_ref(str(latest_ref), owner_session_id=owner_session_id)
                if ref_payload is not None:
                    return (
                        f"{ref_payload['ref']} · {ref_payload['provider_name']} ({ref_payload['provider_kind']}) · "
                        f"mode={ref_payload['execution_mode']} · "
                        f"{ref_payload['url']}\n\n{ref_payload['content']}"
                    )
            return f"Browser session '{session_id}' has no captured snapshots yet."
        return "Error: browser_session read requires a session_id or ref."

    if normalized_action == "close":
        sid = session_id.strip()
        if not sid:
            return "Error: browser_session close requires a session_id."
        try:
            live_browser_runtime.close_session(owner_session_id=owner_session_id, session_id=sid)
        except LiveBrowserError:
            pass
        closed_payload = browser_session_runtime.close_session(sid, owner_session_id=owner_session_id)
        if closed_payload is None:
            return f"Error: Browser session '{sid}' was not found."
        return f"Closed browser session {sid}."

    return "Error: Unsupported browser_session action. Use providers, open, navigate, list, read, snapshot, wait, scroll, or close."


@tool
def browser_interact(
    action: str,
    session_id: str,
    ref: str,
    expected_revision: str,
    value: str = "",
    submit: bool = False,
) -> str:
    """Execute an approval-gated interactive action on a live browser session.

    Args:
        action: One of click, fill, type, or select.
        session_id: Active live browser session id.
        ref: Interactive element ref (e.g. e1) from the latest interactive snapshot.
        expected_revision: Exact Revision digest from the latest interactive snapshot.
        value: Text value for fill/type or option value for select (never pass secret:// refs).
        submit: When True on type, press Enter after typing.
    """
    owner_session_id = _require_owner_session_id()
    if owner_session_id is None:
        return "Error: browser_interact requires an active session."

    try:
        parsed_action = LiveBrowserAction(action.strip().lower())
    except ValueError:
        return "Error: browser_interact action must be click, fill, type, or select."

    sid = session_id.strip()
    if not sid:
        return "Error: browser_interact requires a session_id."
    session_payload = browser_session_runtime.get_session(sid, owner_session_id=owner_session_id)
    if session_payload is None:
        return f"Error: Browser session '{sid}' was not found."
    quarantined_err = _ensure_not_quarantined(session_payload, sid)
    if quarantined_err:
        return quarantined_err

    current_url = str(session_payload.get("url") or "")
    seam_err = _check_unwrapped_seam(current_url, parsed_action.value)
    if seam_err:
        return seam_err

    value_sha256 = ""
    value_bytes = 0
    digest_fields: dict[str, object] = {}
    if parsed_action != LiveBrowserAction.CLICK:
        value_sha256, value_bytes = _value_digest_fields(value)
        digest_fields = {"value_sha256": value_sha256, "value_bytes": value_bytes}
    try:
        result = live_browser_runtime.interact(
            owner_session_id=owner_session_id,
            session_id=sid,
            action=parsed_action,
            ref=ref.strip(),
            expected_revision=expected_revision.strip(),
            value=value,
            submit=submit,
        )
    except LiveBrowserError as exc:
        return _handle_live_error(exc, action=parsed_action.value, url=current_url)

    payload = browser_session_runtime.record_live_action(
        owner_session_id=owner_session_id,
        session_id=sid,
        action=parsed_action.value,
        url=result.target_url,
        content=result.snapshot.content,
        ref_target=result.ref,
        value_sha256=value_sha256,
        value_bytes=value_bytes,
        is_submit=result.is_submit,
    )
    mutation_err = _session_mutation_error(payload, sid)
    if mutation_err:
        return mutation_err
    assert payload is not None
    _log_live_outcome(
        action=parsed_action.value,
        url=result.target_url,
        outcome="succeeded",
        extra={"element_ref": result.ref, "is_submit": result.is_submit, **digest_fields},
    )
    return (
        f"Executed {parsed_action.value} on [{result.ref}] in session {sid}. "
        f"Latest ref: {payload['latest_ref']}. Revision: {result.snapshot.revision}.\n\n"
        f"{payload['content']}"
    )


def _redact_interact_audit_arguments(arguments: dict[str, object]) -> dict[str, object]:
    """Never store raw form/typed input values in AuditEvent payloads."""
    sanitized: dict[str, object] = {}
    for key, val in arguments.items():
        if key == "value":
            digest_hex, byte_len = _value_digest_fields(str("" if val is None else val))
            sanitized["value_sha256"] = digest_hex
            sanitized["value_bytes"] = byte_len
            continue
        sanitized[key] = val
    return sanitized


def _browser_interact_approval_context(arguments: dict[str, object]) -> dict[str, object] | None:
    """Bind exact payload digest for sensitive browser actions (#1316)."""
    raw_action = str(arguments.get("action") or "").strip().lower()
    sid = str(arguments.get("session_id") or "").strip()
    ref = str(arguments.get("ref") or "").strip()
    submit_flag = bool(arguments.get("submit"))
    owner_session_id = _require_owner_session_id() or ""

    peeked = (
        live_browser_runtime.peek_element(
            owner_session_id=owner_session_id,
            session_id=sid,
            ref=ref,
        )
        if owner_session_id and sid and ref
        else None
    )
    element = peeked[1] if peeked is not None else None
    origin = peeked[0] if peeked is not None else ""
    if not origin and owner_session_id and sid:
        session_payload = browser_session_runtime.get_session(sid, owner_session_id=owner_session_id)
        if isinstance(session_payload, dict):
            origin = str(session_payload.get("url") or "")

    effective_action_kind: str | None = None
    if raw_action in EXACT_APPROVAL_REQUIRED_ACTIONS:
        effective_action_kind = raw_action
    elif submit_flag or (element is not None and element.is_submit):
        effective_action_kind = BrowserApprovalActionKind.SUBMIT.value

    if effective_action_kind is None:
        return None

    raw_value = "" if arguments.get("value") is None else str(arguments.get("value"))
    value_sha256, value_bytes = _value_digest_fields(raw_value)
    digest = compute_browser_action_payload_digest(
        origin=origin,
        action_kind=effective_action_kind,
        target=ref,
        value_sha256=value_sha256,
        session_id=sid,
        profile_id=owner_session_id,
    )
    return {
        "origin": _normalize_origin_for_digest(origin),
        "action_kind": effective_action_kind,
        "target": ref,
        "value_sha256": value_sha256,
        "value_bytes": value_bytes,
        "payload_digest": digest,
        "require_exact_payload_digest": True,
    }


def _browser_session_admission(arguments: dict):
    """#1327: the browser seam admits only actions that touch a browser."""
    if str(arguments.get("action") or "list").strip().lower() not in _SEAM_ADMITTED_SESSION_ACTIONS:
        return None
    return browser_call_admission(arguments)


# #1327: browser_session and browser_interact consume the browser seam; wrappers
# admit live browser actions through these hooks.
setattr(browser_session, "get_capability_admission", _browser_session_admission)
setattr(browser_interact, "get_capability_admission", browser_call_admission)
setattr(browser_interact, "get_approval_context", _browser_interact_approval_context)
setattr(browser_interact, "get_audit_arguments", _redact_interact_audit_arguments)
