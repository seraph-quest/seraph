"""Approval wrappers for high-risk tool invocations."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import time
from typing import Any
from uuid import uuid4

from smolagents import Tool

from src.approval.exceptions import ApprovalRequired
from src.approval.grant_scopes import (
    GrantScope,
    LowRiskActionKind,
    SessionLowRiskGrantDecision,
    WriteRiskTier,
    coerce_low_risk_action,
    session_low_risk_grant_store,
)
from src.approval.metadata import approval_wire_metadata
from src.approval.identity import (
    approval_owner_operator_session_id,
    build_approval_owner_details,
)
from src.approval.repository import (
    EXACT_PAYLOAD_APPROVAL_TOOLS,
    approval_repository,
    fingerprint_tool_call,
)
from src.approval.runtime import (
    get_current_approval_mode,
    get_current_session_id,
    get_current_trust_principal,
)
from src.auth.cancellation import assert_runtime_not_revoked
from src.audit.formatting import format_tool_call_summary, redact_for_audit
from src.audit.repository import audit_repository
from src.extensions.capability_execution import (
    _ADOPTED_CAPABILITIES,
    build_capability_request,
    current_capability_execution_host,
)
from src.security.trust_contract import (
    AuthorityGrant,
    ContentOrigin,
    DestinationClass,
    EgressClass,
    NO_OBJECT,
    NO_RESOURCE_LIMITS,
    NO_SECRET_SCOPE,
    NO_TRANSFORMATION,
    PrincipalType,
    TrustDestination,
    TrustOperation,
    TrustPrincipal,
    TrustProvenance,
    TrustRequest,
    TrustResource,
    authority_scope_digest,
    canonical_digest,
    evaluate_trust,
)
from src.tools.policy import (
    get_current_tool_policy_mode,
    get_tool_approval_behavior,
    get_tool_execution_boundaries,
    get_tool_risk_level,
)


def _run_async(coro):
    return asyncio.run(coro)


def _canonical_metadata_digest(value: Any) -> str:
    normalized = json.loads(json.dumps(value, sort_keys=True, default=str))
    return canonical_digest(normalized)


def _tool_preflight_error(tool: Tool, arguments: dict[str, Any]) -> str | None:
    """A typed refusal to return before any approval is created, if the tool has one.

    Walks wrapper chains (audit/secret-ref) so a wrapped tool's precondition,
    such as an unavailable OS sandbox, never turns into an approval prompt.
    """
    current: object | None = tool
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        hook = getattr(current, "get_approval_preflight_error", None)
        if callable(hook):
            result = hook(arguments)
            return result if isinstance(result, str) and result else None
        current = getattr(current, "wrapped_tool", None)
    return None


def _tool_approval_context(tool: Tool, arguments: dict[str, Any]) -> dict[str, Any] | None:
    hook = getattr(tool, "get_approval_context", None)
    if not callable(hook):
        return None
    payload = hook(arguments)
    if isinstance(payload, dict) and payload:
        return payload
    return None


_admission_scope: ContextVar[dict[str, Any] | None] = ContextVar("tool_admission_scope", default=None)


@contextmanager
def admission_scope():
    """One fresh scope for exactly one wrapper invocation (#1331).

    What a capability admission resolves for this call (the plan an admitted
    source mutation executes) lives here, from the admission hook through the
    approval's consumption to the call, and is discarded when the invocation
    ends however it ends: no later call can ever pick it up. Approval and
    authority wrappers must not be nested on the same tool: an inner wrapper
    would open its own scope and hide what the outer one resolved.
    """
    token = _admission_scope.set({})
    try:
        yield
    finally:
        _admission_scope.reset(token)


def current_admission_scope() -> dict[str, Any] | None:
    """The current invocation's admission scope, or ``None`` outside a wrapper invocation."""
    return _admission_scope.get()


def _tool_capability_admission(tool: Tool, arguments: dict[str, Any]):
    """The wrapped tool's own capability admission for these arguments, if it declares one.

    A tool that reaches a gated capability through an adapter (#1331: a source
    mutation bound to an MCP server) declares ``get_capability_admission``; it
    returns a synchronous check, or ``None`` when these arguments need none. The
    wrapper chain is walked through ``wrapped_tool`` so audit and secret-ref
    wrappers need not forward it.
    """
    current: object | None = tool
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        hook = getattr(current, "get_capability_admission", None)
        if callable(hook):
            admission = hook(arguments)
            return admission if callable(admission) else None
        current = getattr(current, "wrapped_tool", None)
    return None


def _admission_for(tool: Tool, arguments: dict[str, Any], *, is_mcp: bool):
    """The one admission check of this call: the MCP seam for an MCP tool, else the tool's own."""
    if is_mcp:
        from src.runtime_plugins.external_adapters import require_call
        return require_call
    return _tool_capability_admission(tool, arguments)


logger = logging.getLogger(__name__)


def _run_admission(check) -> None:
    """Run one capability admission check outside any transaction, then its refusal follow-up."""
    try:
        check()
    except Exception as refused:
        _after_admission_refusal(refused)
        raise


def _after_admission_refusal(refused: BaseException) -> None:
    """#1327: a refusal's own follow-up (its audit event), run after it left any transaction.

    A capability admission may run inside the approval's consuming writer, where
    nothing else may be written; a refusal carries what it records as
    ``after_refusal`` and the wrapper runs it here, once the writer rolled back.
    """
    follow_up = getattr(refused, "after_refusal", None)
    if callable(follow_up):
        try:
            follow_up()
        except Exception:
            logger.debug("capability admission refusal follow-up failed", exc_info=True)


def _secret_ref_fields(arguments: dict[str, Any]) -> list[str]:
    def _contains_ref(value: Any) -> bool:
        if isinstance(value, str):
            return "secret://" in value
        if isinstance(value, dict):
            return any(_contains_ref(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(_contains_ref(item) for item in value)
        return False

    return sorted(str(key) for key, value in arguments.items() if _contains_ref(value))


def _capability_authority_request(
    *,
    session_id: str | None,
    principal: TrustPrincipal | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> TrustRequest:
    safe_arguments = redact_for_audit(arguments)
    data_digest = _canonical_metadata_digest(safe_arguments)
    secret_ref_fields = _secret_ref_fields(arguments)
    effective_principal = principal
    if effective_principal is None:
        effective_principal = TrustPrincipal(
            principal_id="unbound-runtime",
            principal_type=PrincipalType.ANONYMOUS,
            authenticated=False,
        )
    destination = TrustDestination(
        destination_id="seraph-capability-runtime",
        destination_class=DestinationClass.LOCAL_RUNTIME,
    )
    resource = TrustResource(
        resource_type="capability",
        resource_id=f"capability:{canonical_digest(tool_name)[:24]}",
        object_digest=NO_OBJECT,
    )
    request_session_id = session_id or ""
    request_job_id = effective_principal.job_id
    return TrustRequest(
        principal=effective_principal,
        provenance=(
            TrustProvenance(
                origin=ContentOrigin.PROVIDER_OUTPUT,
                source_id="provider-output",
                data_digest=data_digest,
                egress_class=EgressClass.LOCAL_ONLY,
                instruction_authority=False,
            ),
        ),
        destination=destination,
        operation=TrustOperation.CAPABILITY_CALL,
        required_grant=AuthorityGrant.CAPABILITY_EXECUTE,
        capability_id=tool_name,
        capability_version="legacy",
        data_digest=data_digest,
        secret_scope_digest=(
            canonical_digest({"secret_ref_fields": secret_ref_fields})
            if secret_ref_fields
            else NO_SECRET_SCOPE
        ),
        resource_limits_digest=NO_RESOURCE_LIMITS,
        transformation_digest=NO_TRANSFORMATION,
        authority_scope_digest=authority_scope_digest(
            required_grant=AuthorityGrant.CAPABILITY_EXECUTE,
            capability_id=tool_name,
            destination=destination,
            resource=resource,
        ),
        resource=resource,
        session_id=request_session_id,
        job_id=request_job_id,
        request_id=f"request:{uuid4().hex}",
        attempt_id=f"attempt:{uuid4().hex}",
        replay_id=f"replay:{uuid4().hex}",
        decision_expires_at=time.time() + 60.0,
        egress_class=EgressClass.LOCAL_ONLY,
    )


def _require_capability_authority(
    *,
    session_id: str | None,
    principal: TrustPrincipal | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    """Fail closed before a governed tool can reach its wrapped implementation."""
    if session_id is None or principal is None:
        raise PermissionError(
            f"Tool '{tool_name}' is blocked because runtime authority is unavailable."
        )
    authority_decision = evaluate_trust(
        _capability_authority_request(
            session_id=session_id,
            principal=principal,
            tool_name=tool_name,
            arguments=arguments,
        )
    )
    if not authority_decision.allowed:
        raise PermissionError(
            f"Tool '{tool_name}' is blocked because runtime authority is unavailable "
            f"({authority_decision.reason_code})."
        )


def require_capability_authority(
    *,
    session_id: str | None,
    principal: TrustPrincipal | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    """Apply the shared capability boundary to a non-Tool execution adapter.

    Some public or scheduled adapters return structured data rather than a
    smolagents ``Tool`` instance.  They still need the exact same fail-closed
    authority decision before reaching an external or stateful implementation.
    The arguments are used only for the canonical digest; denial messages stay
    content-free.
    """
    assert_runtime_not_revoked()
    _require_capability_authority(
        session_id=session_id,
        principal=principal,
        tool_name=tool_name,
        arguments=arguments,
    )
    # A revocation guard may change while the trust decision is being made;
    # mirror AuthorityTool's final check before the adapter crosses its
    # external or stateful execution boundary.
    assert_runtime_not_revoked()


class AuthorityTool(Tool):
    """Require the shared capability decision without creating an approval."""

    skip_forward_signature_validation = True

    def __init__(self, wrapped_tool: Tool, *, is_mcp: bool = False):
        super().__init__()
        self.wrapped_tool = wrapped_tool
        self.is_mcp = is_mcp
        self.name = str(getattr(wrapped_tool, "name", "wrapped_tool"))
        description = getattr(wrapped_tool, "description", "")
        self.description = description if isinstance(description, str) else ""
        inputs = getattr(wrapped_tool, "inputs", {})
        self.inputs = inputs if isinstance(inputs, dict) else {}
        output_type = getattr(wrapped_tool, "output_type", "string")
        self.output_type = output_type if isinstance(output_type, str) else "string"
        output_schema = getattr(wrapped_tool, "output_schema", None)
        self.output_schema = output_schema if isinstance(output_schema, dict) else None
        self.is_initialized = True

    def forward(self, *args, **kwargs):
        # ``Tool.forward`` is a public escape hatch used by a few internal
        # adapters. Route it through the same authority and adopted-capability
        # boundary as normal calls so a caller cannot bypass the final host by
        # selecting a different Tool entry point.
        return self.__call__(*args, **kwargs)

    def __call__(self, *args, sanitize_inputs_outputs: bool = False, **kwargs):
        # #1331: one admission scope per invocation; nothing resolved here outlives it.
        with admission_scope():
            assert_runtime_not_revoked()
            _refuse_card_tool_not_allowed(self.wrapped_tool, self.name, is_mcp=self.is_mcp)
            session_id = get_current_session_id()
            principal = get_current_trust_principal()
            arguments = self._normalize_invocation(args, kwargs)
            _require_capability_authority(
                session_id=session_id,
                principal=principal,
                tool_name=self.name,
                arguments=arguments,
            )
            # Revocation can change while the trust decision is being evaluated;
            # recheck immediately before crossing the wrapped execution boundary.
            assert_runtime_not_revoked()
            # #1331 admission: no durable commit admits this call, so its capability
            # (the MCP seam for an MCP tool) decides here, the last step before the call.
            admission = _admission_for(self.wrapped_tool, arguments, is_mcp=self.is_mcp)
            if admission is not None:
                _run_admission(admission)
            return _invoke_adopted_tool(
                wrapped_tool=self.wrapped_tool,
                tool_name=self.name,
                arguments=arguments,
                args=args,
                kwargs=kwargs,
                sanitize_inputs_outputs=sanitize_inputs_outputs,
                principal=principal,
                session_id=session_id,
            )

    def get_approval_context(self, arguments: dict[str, Any]) -> dict[str, Any] | None:
        hook = getattr(self.wrapped_tool, "get_approval_context", None)
        if callable(hook):
            return hook(arguments)
        return None

    def _normalize_invocation(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        if len(args) == 1 and not kwargs and isinstance(args[0], dict):
            return args[0]
        if kwargs:
            return kwargs
        input_names = list(self.inputs.keys())
        return {
            name: args[idx]
            for idx, name in enumerate(input_names)
            if idx < len(args)
        }


_NON_GOVERNED_BOUNDARIES = frozenset({"conversation", "conversation_state"})


def _requires_authority_gate(tool: Tool, *, is_mcp: bool) -> bool:
    """Gate executable/data-bound tools while preserving pure conversation helpers."""
    if is_mcp:
        return True
    boundaries = get_tool_execution_boundaries(tool.name, tool=tool)
    return bool(boundaries) and any(
        boundary not in _NON_GOVERNED_BOUNDARIES for boundary in boundaries
    )


def _card_server(tool: object, *, is_mcp: bool) -> str | None:
    if not is_mcp:
        return None
    from src.tools.policy import get_tool_source_context
    context = get_tool_source_context(tool)
    server = context.get("server_name") if isinstance(context, dict) else None
    return server if isinstance(server, str) and server else None


def _card_always_asks(tool: object, tool_name: str, *, is_mcp: bool) -> bool:
    """#1309 S6: every tool of an MCP server the Accounts card manages asks every time.

    Read from the server's current config at call time. A server the card does
    not manage keeps the approval mode's answer.
    """
    server = _card_server(tool, is_mcp=is_mcp)
    if server is None:
        return False
    from src.tools.mcp_manager import mcp_manager
    return mcp_manager.tool_always_asks(server, tool_name)


def _evaluate_session_low_risk_grant(
    *,
    tool: Tool,
    tool_name: str,
    is_mcp: bool,
    effective_risk_level: str,
    arguments: dict[str, Any],
    approval_context: dict[str, Any] | None,
    principal: TrustPrincipal | None,
) -> tuple[LowRiskActionKind | None, SessionLowRiskGrantDecision | None, str | None]:
    """Evaluate ADR-044 ``SESSION_LOW_RISK`` eligibility; fail closed to ``EXACT_PAYLOAD_ONCE``."""
    if (
        is_mcp
        or tool_name.startswith("mcp_")
        or _card_always_asks(tool, tool_name, is_mcp=is_mcp)
        or tool_name in EXACT_PAYLOAD_APPROVAL_TOOLS
        or tool_name in _ADOPTED_CAPABILITIES
        or str(effective_risk_level or "").strip().lower() != "low"
        or not isinstance(approval_context, dict)
    ):
        return None, None, None
    raw_tier = approval_context.get("risk_tier")
    if raw_tier != WriteRiskTier.LOW_RISK_REVERSIBLE.value:
        return None, None, None
    raw_action = approval_context.get("action_kind")
    low_risk_action = coerce_low_risk_action(raw_action) if isinstance(raw_action, str) else None
    if low_risk_action is None:
        return None, None, None

    if (
        principal is None
        or principal.authenticated is not True
        or getattr(principal, "revoked", False) is True
    ):
        return low_risk_action, None, None
    owner_principal_id = str(principal.principal_id or "").strip()
    # Require explicit auth operator_session_id; never fall back to conversation_id.
    operator_session_id = str(getattr(principal, "operator_session_id", "") or "").strip()
    if not owner_principal_id or not operator_session_id:
        return low_risk_action, None, None

    target_path: Any = None
    append_bytes: Any = None
    if low_risk_action is LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND:
        ctx_has_path = "target_path" in approval_context
        arg_has_path = "target_path" in arguments or "path" in arguments
        arg_path = arguments.get("target_path") if "target_path" in arguments else arguments.get("path")
        if ctx_has_path and arg_has_path:
            ctx_path = approval_context.get("target_path")
            if not isinstance(ctx_path, str) or not isinstance(arg_path, str) or ctx_path != arg_path:
                return low_risk_action, None, None
            target_path = ctx_path
        else:
            target_path = approval_context.get("target_path") if ctx_has_path else arg_path

        content_bytes = (
            len(arguments["content"].encode("utf-8"))
            if isinstance(arguments.get("content"), str)
            else None
        )
        if "append_bytes" in approval_context:
            ctx_bytes = approval_context.get("append_bytes")
            if type(ctx_bytes) is not int or ctx_bytes < 1:
                return low_risk_action, None, None
            append_bytes = max(ctx_bytes, content_bytes) if content_bytes is not None else ctx_bytes
        else:
            append_bytes = content_bytes

    decision = session_low_risk_grant_store.evaluate(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
        action_kind=low_risk_action,
        target_path=target_path,
        append_bytes=append_bytes,
    )
    return low_risk_action, decision, operator_session_id


def _refuse_card_tool_not_allowed(tool: object, tool_name: str, *, is_mcp: bool) -> None:
    """#1309 S6: a card-managed server's tool runs only while it is on the allow list.

    Checked on every invocation, so taking a tool off the card refuses the very
    next call, even in a turn that already holds the tool. Nothing is asked,
    approved or contacted.
    """
    server = _card_server(tool, is_mcp=is_mcp)
    if server is None:
        return
    from src.tools.mcp_manager import MCPToolNotAllowed, mcp_manager
    code = mcp_manager.card_tool_refusal(server, tool_name)
    if code is not None:
        raise MCPToolNotAllowed(code, server, tool_name)


class ApprovalTool(Tool):
    """Tool wrapper that pauses high-risk actions pending approval."""

    skip_forward_signature_validation = True

    def __init__(
        self,
        wrapped_tool: Tool,
        *,
        force_approval: bool = False,
        is_mcp: bool = False,
        risk_level_override: str | None = None,
    ):
        super().__init__()
        self.wrapped_tool = wrapped_tool
        self.force_approval = force_approval
        self.is_mcp = is_mcp
        self.risk_level_override = risk_level_override if isinstance(risk_level_override, str) else None
        self.name = str(getattr(wrapped_tool, "name", "wrapped_tool"))
        description = getattr(wrapped_tool, "description", "")
        self.description = description if isinstance(description, str) else ""
        inputs = getattr(wrapped_tool, "inputs", {})
        self.inputs = inputs if isinstance(inputs, dict) else {}
        output_type = getattr(wrapped_tool, "output_type", "string")
        self.output_type = output_type if isinstance(output_type, str) else "string"
        output_schema = getattr(wrapped_tool, "output_schema", None)
        self.output_schema = output_schema if isinstance(output_schema, dict) else None
        self.is_initialized = True

    def forward(self, *args, **kwargs):
        return self.__call__(*args, **kwargs)

    def __call__(self, *args, sanitize_inputs_outputs: bool = False, **kwargs):
        # #1331: one admission scope per invocation; nothing resolved here outlives it.
        with admission_scope():
            assert_runtime_not_revoked()
            _refuse_card_tool_not_allowed(self.wrapped_tool, self.name, is_mcp=self.is_mcp)
            approval_mode = get_current_approval_mode()
            session_id = get_current_session_id()
            arguments = self._normalize_invocation(args, kwargs)
            principal = get_current_trust_principal()
            _require_capability_authority(
                session_id=session_id,
                principal=principal,
                tool_name=self.name,
                arguments=arguments,
            )
            assert_runtime_not_revoked()

            approval_behavior = (
                "always"
                if self.force_approval or _card_always_asks(self.wrapped_tool, self.name, is_mcp=self.is_mcp)
                else get_tool_approval_behavior(self.name, is_mcp=self.is_mcp)
            )
            # #1331: the capability admission of this call (the MCP seam for an MCP
            # tool, or the wrapped tool's own declared check).
            mcp_admission = _admission_for(self.wrapped_tool, arguments, is_mcp=self.is_mcp)
            if approval_behavior != "always" and approval_mode != "high_risk":
                if mcp_admission is not None:
                    # No approval commit admits this call; decided here.
                    _run_admission(mcp_admission)
                return _invoke_adopted_tool(
                    wrapped_tool=self.wrapped_tool,
                    tool_name=self.name,
                    arguments=arguments,
                    args=args,
                    kwargs=kwargs,
                    sanitize_inputs_outputs=sanitize_inputs_outputs,
                    principal=principal,
                    session_id=session_id,
                )

            # #1103: a tool that cannot run on this host (the OS process sandbox
            # is unavailable) answers its typed refusal before any approval is
            # created or consumed, so the operator is never asked to approve it.
            preflight_error = _tool_preflight_error(self.wrapped_tool, arguments)
            if preflight_error is not None:
                return preflight_error
            approval_context = _tool_approval_context(self.wrapped_tool, arguments)
            # A workflow approval must be tied to the durable run that will
            # consume it.  The runtime principal carries that identity while a
            # workflow step is executing; persist it in the same binding that is
            # fingerprinted and returned by the approval repository.
            workflow_run_identity = str(
                getattr(principal, "job_id", "") or ""
            ).strip()
            if workflow_run_identity:
                approval_context = dict(approval_context or {})
                approval_context.setdefault("workflow_run_identity", workflow_run_identity)
            fingerprint = fingerprint_tool_call(
                self.name,
                arguments,
                approval_context=approval_context,
            )
            try:
                consumed_approval = _run_async(
                    approval_repository.consume_approved(
                        session_id=session_id,
                        tool_name=self.name,
                        fingerprint=fingerprint,
                        owner_operator_session_id=approval_owner_operator_session_id(
                            session_id=session_id,
                            principal=principal,
                        ),
                        owner_principal_id=(
                            str(principal.principal_id).strip()
                            if principal is not None and principal.principal_id
                            else None
                        ),
                        approval_binding=approval_context,
                        # #1331: an MCP call is admitted inside the consuming transaction,
                        # so a refusal leaves the approval approved and unconsumed.
                        admit=mcp_admission,
                    )
                )
            except Exception as refused:
                # The consuming writer rolled back; the refusal's follow-up runs now.
                _after_admission_refusal(refused)
                raise
            if consumed_approval:
                assert_runtime_not_revoked()
                approval_binding = consumed_approval if isinstance(consumed_approval, dict) else None
                return _invoke_adopted_tool(
                    wrapped_tool=self.wrapped_tool,
                    tool_name=self.name,
                    arguments=arguments,
                    args=args,
                    kwargs=kwargs,
                    sanitize_inputs_outputs=sanitize_inputs_outputs,
                    principal=principal,
                    session_id=session_id,
                    approval_id=(
                        str(consumed_approval.get("approval_id") or "")
                        if isinstance(consumed_approval, dict)
                        else ""
                    ),
                    approval_digest=(
                        str(consumed_approval.get("fingerprint") or "")
                        if isinstance(consumed_approval, dict)
                        else ""
                    ),
                    approval_binding=approval_binding,
                )

            risk_level = self.risk_level_override or get_tool_risk_level(self.name, is_mcp=self.is_mcp)
            low_risk_action, session_grant_decision, grant_operator_session_id = (
                _evaluate_session_low_risk_grant(
                    tool=self.wrapped_tool,
                    tool_name=self.name,
                    is_mcp=self.is_mcp,
                    effective_risk_level=risk_level,
                    arguments=arguments,
                    approval_context=approval_context,
                    principal=principal,
                )
            )
            if (
                low_risk_action is not None
                and session_grant_decision is not None
                and session_grant_decision.allowed
                and session_grant_decision.grant_scope is GrantScope.SESSION_LOW_RISK
            ):
                assert_runtime_not_revoked()
                if mcp_admission is not None:
                    _run_admission(mcp_admission)
                _run_async(
                    audit_repository.log_event(
                        session_id=session_id,
                        actor="agent",
                        event_type="session_low_risk_grant_used",
                        tool_name=self.name,
                        risk_level=WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                        policy_mode=get_current_tool_policy_mode(),
                        summary=(
                            f"Executed low-risk action {low_risk_action.value} "
                            f"under session grant {session_grant_decision.grant_id}"
                        ),
                        details={
                            "grant_scope": GrantScope.SESSION_LOW_RISK.value,
                            "grant_id": session_grant_decision.grant_id,
                            "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                            "action_kind": low_risk_action.value,
                            "operator_session_id": grant_operator_session_id,
                        },
                    )
                )
                assert_runtime_not_revoked()
                return _invoke_adopted_tool(
                    wrapped_tool=self.wrapped_tool,
                    tool_name=self.name,
                    arguments=arguments,
                    args=args,
                    kwargs=kwargs,
                    sanitize_inputs_outputs=sanitize_inputs_outputs,
                    principal=principal,
                    session_id=session_id,
                )

            summary = format_tool_call_summary(self.name, arguments, set())
            notes = (approval_context or {}).get("approval_notes")
            if isinstance(notes, list) and notes and all(isinstance(note, str) for note in notes):
                summary = f"{summary} | " + " ".join(notes)
            fallback_context = dict(approval_context or {})
            if low_risk_action is not None:
                fallback_context["grant_scope"] = GrantScope.EXACT_PAYLOAD_ONCE.value
                fallback_context["risk_tier"] = WriteRiskTier.LOW_RISK_REVERSIBLE.value
                fallback_context["action_kind"] = low_risk_action.value
            # Pending approvals are durable capabilities, so they need a bounded
            # decision window even when the wrapped tool did not provide one.
            approval_expires_at = time.time() + 5 * 60.0
            approval_owner_details = build_approval_owner_details(
                session_id=session_id,
                principal=principal,
            )
            principal_type = getattr(getattr(principal, "principal_type", None), "value", getattr(principal, "principal_type", ""))
            owner_kind = "user" if str(principal_type or "").strip().lower() == "operator" else (
                "service" if str(principal_type or "").strip().lower() == "service" else ""
            )
            if owner_kind:
                approval_owner_details["owner_kind"] = owner_kind
            if workflow_run_identity:
                approval_owner_details["workflow_run_identity"] = workflow_run_identity
            exact_payload_details: dict[str, Any] = {}
            if fallback_context.get("require_exact_payload_digest") is True:
                exact_payload_details["require_exact_payload_digest"] = True
                if isinstance(fallback_context.get("payload_digest"), str) and fallback_context["payload_digest"]:
                    exact_payload_details["payload_digest"] = fallback_context["payload_digest"]
            audit_hook = getattr(self.wrapped_tool, "get_audit_arguments", None)
            custom_audit_arguments = (
                audit_hook(arguments)
                if exact_payload_details and callable(audit_hook)
                else None
            )
            if isinstance(custom_audit_arguments, dict):
                safe_approval_arguments = redact_for_audit(custom_audit_arguments)
                for digest_key in ("value_sha256", "value_bytes"):
                    if digest_key in custom_audit_arguments and digest_key in safe_approval_arguments:
                        safe_approval_arguments[digest_key] = custom_audit_arguments[digest_key]
            else:
                safe_approval_arguments = redact_for_audit(arguments)
            request = _run_async(
                approval_repository.get_or_create_pending(
                    session_id=session_id,
                    tool_name=self.name,
                    risk_level=risk_level,
                    summary=summary,
                    fingerprint=fingerprint,
                    details={
                        "arguments": safe_approval_arguments,
                        **approval_owner_details,
                        **exact_payload_details,
                        **({"approval_context": fallback_context} if fallback_context else {}),
                        "approval_expires_at": approval_expires_at,
                        "expires_at": approval_expires_at,
                        **approval_wire_metadata(
                            {
                                **fallback_context,
                                "expires_at": approval_expires_at,
                            }
                        ),
                    },
                )
            )
            wire_metadata = approval_wire_metadata(
                {
                    **fallback_context,
                    "expires_at": approval_expires_at,
                }
            )
            raise ApprovalRequired(
                approval_id=request.id,
                session_id=session_id,
                tool_name=self.name,
                risk_level=request.risk_level,
                summary=summary,
                **wire_metadata,
            )

    def _normalize_invocation(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        if len(args) == 1 and not kwargs and isinstance(args[0], dict):
            return args[0]
        if kwargs:
            return kwargs
        input_names = list(self.inputs.keys())
        return {
            name: args[idx]
            for idx, name in enumerate(input_names)
            if idx < len(args)
        }


def _invoke_adopted_tool(
    *,
    wrapped_tool: Tool,
    tool_name: str,
    arguments: dict[str, Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    sanitize_inputs_outputs: bool,
    principal: TrustPrincipal | None,
    session_id: str | None,
    approval_id: str = "",
    approval_digest: str = "",
    approval_binding: dict[str, Any] | None = None,
) -> Any:
    """Cross the durable host for adopted local filesystem/process tools."""
    if tool_name not in _ADOPTED_CAPABILITIES:
        return wrapped_tool(
            *args,
            sanitize_inputs_outputs=sanitize_inputs_outputs,
            **kwargs,
        )
    if not _is_native_adopted_tool(wrapped_tool, tool_name):
        raise PermissionError(
            f"Tool '{tool_name}' is blocked because its adapter is not registered as a native capability."
        )
    if principal is None or session_id is None:
        # The authority check above normally catches this; keeping the guard
        # here makes the host helper safe when called by a future wrapper.
        raise PermissionError(f"Tool '{tool_name}' is blocked because runtime authority is unavailable.")
    request = build_capability_request(
        capability_id=tool_name,
        arguments=arguments,
        owner_principal_id=principal.principal_id,
        session_id=session_id,
        job_id=principal.job_id,
        approval_id=approval_id,
        approval_digest=approval_digest,
        approval_binding=approval_binding,
    )
    host = current_capability_execution_host()
    _, receipt = host._execute_adopted(request)  # noqa: SLF001 - wrapper-owned adapter hook
    if receipt.state != "succeeded":
        raise PermissionError(f"Tool '{tool_name}' execution did not complete ({receipt.state}).")
    return receipt.result


def _is_native_adopted_tool(tool: Tool, tool_name: str) -> bool:
    """Recognize the exact bundled adapter through audit/secret wrappers."""
    from src.tools.filesystem_tool import (
        apply_workspace_patch,
        preview_workspace_patch,
        read_file,
        write_file,
    )
    from src.tools.process_tools import (
        list_processes,
        read_process_output,
        run_command,
        start_process,
        stop_process,
    )

    native = {
        "read_file": read_file,
        "write_file": write_file,
        "preview_workspace_patch": preview_workspace_patch,
        "apply_workspace_patch": apply_workspace_patch,
        "run_command": run_command,
        "start_process": start_process,
        "list_processes": list_processes,
        "read_process_output": read_process_output,
        "stop_process": stop_process,
    }.get(tool_name)
    if native is None:
        return False
    current: object | None = tool
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if current is native:
            return True
        current = getattr(current, "wrapped_tool", None)
    return False


def wrap_tools_for_approval(
    tools: list[Tool],
    *,
    treat_all_as_mcp: bool = False,
    risk_overrides: dict[str, str] | None = None,
) -> list[Tool]:
    """Wrap high-risk tools with approval checkpoints."""
    wrapped: list[Tool] = []
    for tool in tools:
        is_mcp = treat_all_as_mcp or tool.name.startswith("mcp_")
        risk_level = (risk_overrides or {}).get(
            tool.name,
            get_tool_risk_level(tool.name, is_mcp=is_mcp),
        )
        approval_behavior = get_tool_approval_behavior(tool.name, is_mcp=is_mcp)
        if risk_level == "high" or approval_behavior == "always":
            wrapped.append(ApprovalTool(tool, is_mcp=is_mcp, risk_level_override=risk_level))
        elif _requires_authority_gate(tool, is_mcp=is_mcp):
            wrapped.append(AuthorityTool(tool, is_mcp=is_mcp))
        else:
            wrapped.append(tool)
    return wrapped


def wrap_tools_with_forced_approval(
    tools: list[Tool],
    *,
    treat_all_as_mcp: bool = False,
    risk_overrides: dict[str, str] | None = None,
) -> list[Tool]:
    """Wrap a tool collection so every invocation pauses for approval."""
    wrapped: list[Tool] = []
    for tool in tools:
        wrapped.append(
            ApprovalTool(
                tool,
                force_approval=True,
                is_mcp=treat_all_as_mcp or tool.name.startswith("mcp_"),
                risk_level_override=(risk_overrides or {}).get(tool.name),
            )
        )
    return wrapped
