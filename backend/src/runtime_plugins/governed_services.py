"""Governed capability and inference services for Cordis consumers (#1018).

A Cordis provider never executes a tool, holds a credential or opens a cost
lane: ``capabilities.invoke`` and ``inference.request`` forward to these Python
owners, which run the existing governed executors (``CapabilityExecutionHost``
and the model-fabric streaming path behind the single
``get_remote_inference_admission_broker()``) for one canonical job/attempt/lease with
an exact input digest. Each call records an intent before the effect and seals
Python's own result; the child's answer is accepted only as an echo of it.
Outputs are bounded and Vault-redacted before they leave Python.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import time

from .contracts import succeeded
from .dispatch import (NativeServiceBlocked, _append_receipt, _canonical, _digest, _run_candidate, _writer, cas_run,
                       read_context)

GOVERNED_JOB_KIND = "runtime_service_governed_v1"
INFERENCE_ROUTES = {"interactive": "cordis_interactive_inference", "background": "cordis_background_inference"}
MAX_OUTPUT_BYTES = 16384
FRAME_BYTES = 1024
MAX_MESSAGES = 4
MAX_MESSAGE_BYTES = 4096
MAX_INFERENCE_TOKENS = 1024
# Executed without an approval prompt only when the executor's effect is read-only.
# preview_workspace_patch returns a pre-encoded JSON diff receipt in which an exact
# Vault value can be escaped or split across lines; it stays approval-gated here.
READ_ONLY_CAPABILITIES = frozenset({"read_file", "list_processes", "read_process_output"})
# Owner-private mail artifacts (encrypted bodies, drafts) are never Cordis-readable (#1092).
MAIL_PRIVATE_ROOT = "artifacts/mail/private"
# Runtime-owned files are never readable through Cordis, whatever their registry class.
RUNTIME_OWNED_PATHS = frozenset({"seraph.db", "seraph.db-wal", "seraph.db-shm", "seraph.db-journal", ".vault-key"})
# Concurrent Cordis inference per operator: a burst can never take the broker's
# per-owner admission slots that interactive chat needs.
CORDIS_INFERENCE_PER_OWNER = 4
_cordis_inflight: dict[str, int] = {}
# Tools that return or manage Vault material are never Cordis capabilities.
SECRET_TOOLS = frozenset({"get_secret", "get_secret_ref", "list_secrets", "store_secret", "delete_secret"})
# Bound Gmail/Calendar adapter operations live in bound_adapters (#1092).
_JSON_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "object": dict, "array": list}


# ---------------------------------------------------------------- descriptors


def _secret_bearing(tool) -> bool:
    """A tool with a declared or secret-looking argument (the #1096 classifier)."""
    from src.tools.sensitive_arguments import argument_sensitivity, looks_secret_bearing
    sensitive, refusal = argument_sensitivity(tool)
    inputs = getattr(tool, "inputs", None) or {}
    return bool(sensitive) or refusal is not None or any(looks_secret_bearing(name) for name in inputs)

def _effect_class(name: str) -> str:
    if name in READ_ONLY_CAPABILITIES:
        return "read_only"
    if name in {"write_file", "apply_workspace_patch"}:
        return "workspace_write"
    if name in {"run_command", "start_process", "stop_process"}:
        return "process_execution"
    return "external_or_unknown"


def capability_descriptors() -> dict[str, dict]:
    """Closed descriptors from the governed tool surface (``factory.get_tools``).

    Only adopted, read-only ``CapabilityExecutionHost`` capabilities are
    invocable; MCP, approval-gated, ungoverned and secret tools are listed as
    blocked with their reason, never dispatched by name.
    """
    from src.agent.factory import get_tools
    from src.extensions.capability_contract import build_native_tool_contract
    from src.extensions.capability_execution import _ADOPTED_CAPABILITIES, CapabilityExecutionLimits
    from src.native_tools.registry import TOOL_METADATA
    from src.tools.mcp_manager import mcp_manager
    limits = CapabilityExecutionLimits()
    mcp_names = {getattr(tool, "name", "") for tool in (getattr(mcp_manager, "get_tools", lambda: [])() or [])}
    descriptors = {}
    for tool in get_tools():
        name = tool.name
        metadata = TOOL_METADATA.get(name, {})
        if name in mcp_names:
            executor, version, reason = "mcp_manager", "mcp-v1", "mcp_invoke_not_bound"
        else:
            executor = "capability_execution_host" if name in _ADOPTED_CAPABILITIES else "native_tool"
            version = build_native_tool_contract(
                name=name, description=metadata.get("description", ""), policy_modes=list(metadata.get("policy_modes", [])),
                risk_level=metadata.get("risk_level", "low"), execution_boundaries=list(metadata.get("execution_boundaries", [])),
                availability="ready", blocked_reason=None, execution=metadata.get("execution"))["version"]
            reason = ("vault_secret_tool_denied" if name in SECRET_TOOLS
                      # #1096: this path checkpoints raw arguments, so a secret-bearing one is never governed here.
                      else "sensitive_argument_denied" if _secret_bearing(tool)
                      else "native_tool_not_governed" if name not in _ADOPTED_CAPABILITIES
                      else "capability_requires_approval" if name not in READ_ONLY_CAPABILITIES else None)
        inputs = {key: {"type": str(spec.get("type", "any")), "nullable": bool(spec.get("nullable", False))}
                  for key, spec in sorted((getattr(tool, "inputs", {}) or {}).items())}
        descriptors["native_tool:" + name] = {
            "capability_id": "native_tool:" + name, "version": str(version), "executor": executor, "tool": name,
            "input_schema": inputs, "output_type": str(getattr(tool, "output_type", "string")),
            "effect_class": _effect_class(name), "permissions": ["capability_execute"],
            "limits": {"max_output_bytes": min(MAX_OUTPUT_BYTES, limits.output_bytes), "cpu_seconds": limits.cpu_seconds,
                       "memory_bytes": limits.memory_bytes, "process_count": limits.process_count,
                       "deadline_seconds": limits.deadline_seconds},
            "state": "available" if reason is None else "blocked", "reason_code": reason}
    return descriptors


def validate_arguments(descriptor: dict, arguments) -> dict:
    """Closed input schema: no unknown fields, required fields present, exact JSON types."""
    if type(arguments) is not dict or len(json.dumps(arguments, ensure_ascii=False).encode()) > 8192:
        raise NativeServiceBlocked("native_capability_schema_invalid")
    schema = descriptor["input_schema"]
    if set(arguments) - set(schema) or any(key not in arguments for key, spec in schema.items() if not spec["nullable"]):
        raise NativeServiceBlocked("native_capability_schema_invalid")
    for key, value in arguments.items():
        expected = _JSON_TYPES.get(schema[key]["type"])
        if value is None and schema[key]["nullable"]:
            continue
        if expected is not None and (not isinstance(value, expected) or (expected is int and type(value) is bool)):
            raise NativeServiceBlocked("native_capability_schema_invalid")
    return arguments


def validate_governed_candidate(candidate) -> dict:
    if type(candidate) is not dict or candidate.get("schema_version") != 1:
        raise NativeServiceBlocked("native_governed_candidate_invalid")
    method = candidate.get("method")
    if method == "capabilities.invoke":
        if set(candidate) != {"schema_version", "method", "capability_id", "version", "arguments", "arguments_digest"}:
            raise NativeServiceBlocked("native_governed_candidate_invalid")
        descriptor = capability_descriptors().get(candidate["capability_id"])
        if descriptor is None:
            raise NativeServiceBlocked("native_capability_unknown")
        if descriptor["state"] != "available":
            raise NativeServiceBlocked(descriptor["reason_code"])
        if candidate["version"] != descriptor["version"]:
            raise NativeServiceBlocked("native_capability_version_changed")
        validate_arguments(descriptor, candidate["arguments"])
        if candidate["arguments_digest"] != _digest(candidate["arguments"]):
            raise NativeServiceBlocked("native_capability_input_digest_changed")
        if "file_path" in candidate["arguments"]:
            _path_allowed(candidate["arguments"]["file_path"])
        return dict(candidate)
    if method == "inference.request":
        if set(candidate) != {"schema_version", "method", "purpose", "messages", "max_tokens"}:
            raise NativeServiceBlocked("native_governed_candidate_invalid")
        messages = candidate["messages"]
        if (candidate["purpose"] not in INFERENCE_ROUTES or type(messages) is not list or not 1 <= len(messages) <= MAX_MESSAGES
                or any(type(item) is not dict or set(item) != {"role", "content"} or item["role"] not in {"system", "user"}
                       or type(item["content"]) is not str or not 0 < len(item["content"].encode()) <= MAX_MESSAGE_BYTES
                       for item in messages)
                or type(candidate["max_tokens"]) is not int or not 1 <= candidate["max_tokens"] <= MAX_INFERENCE_TOKENS):
            raise NativeServiceBlocked("native_inference_candidate_invalid")
        return dict(candidate)
    if method == "connections.invokeBoundAdapter":
        from .bound_adapters import validate_arguments as validate_adapter_arguments
        if set(candidate) != {"schema_version", "method", "operation", "arguments", "arguments_digest"}:
            raise NativeServiceBlocked("native_adapter_operation_unknown")
        validate_adapter_arguments(candidate["operation"], candidate["arguments"])
        if candidate["arguments_digest"] != _digest(candidate["arguments"]):
            raise NativeServiceBlocked("native_adapter_input_digest_changed")
        return dict(candidate)
    raise NativeServiceBlocked("native_governed_candidate_invalid")


def wire_inputs(job_id: str, method: str = "capabilities.invoke") -> dict:
    """The exact plugin-visible request: only the canonical job reference."""
    return {"operation_ref": job_id} if method == "connections.invokeBoundAdapter" else {"request_ref": job_id}


async def _redacted(text: str) -> str:
    """Vault redaction that fails closed: no redaction means no output."""
    from src.vault.redaction import redact_secrets_in_text
    redacted = await redact_secrets_in_text(text, fail_closed=True)
    if text and redacted == "[redaction unavailable]":
        raise NativeServiceBlocked("native_redaction_unavailable")
    return redacted


async def _redacted_value(value):
    """Redact strings before any JSON escaping, so an exact secret match cannot be missed."""
    if isinstance(value, str):
        return await _redacted(value)
    if isinstance(value, dict):
        return {await _redacted_value(key): await _redacted_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [await _redacted_value(item) for item in value]
    return value


def _bounded(text: str) -> str:
    """Read-only output over the cap is truncated with a marker, never failed after the effect."""
    raw = text.encode()
    if len(raw) <= MAX_OUTPUT_BYTES:
        return text
    kept = raw[:MAX_OUTPUT_BYTES - 96].decode("utf-8", errors="ignore")
    return kept + f"\n[output truncated by Seraph: {len(raw) - len(kept.encode())} bytes omitted]"


def _path_allowed(file_path) -> None:
    """Deny Vault/secret/recovery and runtime-owned workspace files after resolving traversal and links."""
    from config.settings import settings
    from src.workspace.state_registry import (UnknownWorkspacePathError, WorkspaceStateClass, WorkspaceStateError,
                                              canonical_workspace_registry, canonical_workspace_root)
    if type(file_path) is not str or not file_path or "\x00" in file_path:
        raise NativeServiceBlocked("native_capability_path_denied")
    root = canonical_workspace_root(settings.workspace_dir)
    try:
        resolved = (root / file_path).resolve(strict=False)
        logical = resolved.relative_to(root.resolve()).as_posix()
    except (OSError, ValueError, RuntimeError) as exc:
        raise NativeServiceBlocked("native_capability_path_denied") from exc
    # Names compare case-folded and NFC-normalised (case-insensitive filesystems), and
    # the target is compared by file identity, so no spelling or link reaches a protected file.
    registry = canonical_workspace_registry(root)
    folded = _fold(logical)
    if logical in {"", "."} or folded.split("/")[0] in {_fold(name) for name in RUNTIME_OWNED_PATHS}:
        raise NativeServiceBlocked("native_capability_path_denied")
    protected = {*RUNTIME_OWNED_PATHS, MAIL_PRIVATE_ROOT, *(spec.logical_path for spec in registry.config.declared_paths
                                         if spec.state_class in {WorkspaceStateClass.SECRET,
                                                                 WorkspaceStateClass.SECRET_RECOVERY})}
    if any(folded == _fold(path) or folded.startswith(_fold(path) + "/") for path in protected):
        raise NativeServiceBlocked("native_capability_path_denied")
    try:
        target = os.stat(resolved)
    except OSError:
        target = None
    if target is not None:
        for path in protected:
            try:
                other = os.stat(root / path)
            except OSError:
                continue
            if (other.st_dev, other.st_ino) == (target.st_dev, target.st_ino):
                raise NativeServiceBlocked("native_capability_path_denied")
    try:
        state = registry.classify_path(logical)
    except UnknownWorkspacePathError:
        return  # An operator file outside every declared owner.
    except WorkspaceStateError as exc:
        raise NativeServiceBlocked("native_capability_path_denied") from exc
    if state in {WorkspaceStateClass.SECRET, WorkspaceStateClass.SECRET_RECOVERY}:
        raise NativeServiceBlocked("native_capability_path_denied")


def _fold(path: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFC", path).casefold()


def _job_grants(run) -> set[str]:
    return {str(item) for item in (json.loads(run.declared_authority_json or "{}").get("grants") or [])}


def recheck_capability(candidate) -> dict:
    """Effect-time policy: the descriptor must still be invocable at the admitted version."""
    descriptor = capability_descriptors().get(candidate["capability_id"])
    tool = candidate["capability_id"].split(":", 1)[1]
    if (descriptor is None or descriptor["state"] != "available" or tool not in READ_ONLY_CAPABILITIES
            or descriptor["version"] != candidate["version"]):
        raise NativeServiceBlocked("native_capability_policy_changed")
    validate_arguments(descriptor, candidate["arguments"])
    if "file_path" in candidate["arguments"]:
        _path_allowed(candidate["arguments"]["file_path"])
    return descriptor


def _frames(text: str) -> list[str]:
    frames, current = [], ""
    for char in text:
        if len((current + char).encode()) > FRAME_BYTES:
            frames.append(current)
            current = ""
        current += char
    return [*frames, current] if current else frames


# ---------------------------------------------------------------- effects

def _approval_mode(run) -> str:
    """The operator's current approval mode, as chat resolves it; never a self-chosen "off"."""
    from src.observer.manager import context_manager
    return context_manager.get_context(owner_principal_id=run.owner_principal_id,
                                       owner_session_id=run.operator_session_id).approval_mode


async def _invoke_capability(run, candidate) -> dict:
    from src.approval.runtime import reset_runtime_context, reset_runtime_fencing_token, set_runtime_context, set_runtime_fencing_token
    from src.extensions.capability_execution import CapabilityExecutionError, build_capability_request, current_capability_execution_host
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
    tool = candidate["capability_id"].split(":", 1)[1]
    # Grants come only from the job's sealed declared authority, never self-granted.
    if AuthorityGrant.CAPABILITY_EXECUTE.value not in _job_grants(run):
        raise NativeServiceBlocked("native_capability_grant_missing")
    principal = TrustPrincipal(principal_id=run.owner_principal_id, principal_type=PrincipalType.OPERATOR,
                               grants=(AuthorityGrant.CAPABILITY_EXECUTE,), session_id=run.session_id,
                               job_id=run.run_identity, operator_session_id=run.operator_session_id)
    tokens = set_runtime_context(run.session_id, _approval_mode(run), trust_principal=principal)
    fence = set_runtime_fencing_token(str(run.fencing_token))
    try:
        request = build_capability_request(capability_id=tool, arguments=candidate["arguments"],
                                           idempotency_key=run.run_identity)
        host = current_capability_execution_host()
        # A cancelled owner leaves the effect running; its thread stays tracked
        # so shutdown joins it instead of abandoning it (#1345).
        from src.utils.background import run_in_tracked_thread
        receipt = await run_in_tracked_thread(host.execute, request, name="cordis-governed-capability")
    except CapabilityExecutionError as exc:
        raise NativeServiceBlocked("native_capability_denied") from exc
    finally:
        reset_runtime_fencing_token(fence)
        reset_runtime_context(tokens)
    if receipt.state != "succeeded":
        # A raising handler is a failed effect, never a successful empty result.
        raise NativeServiceBlocked("native_capability_failed")
    value = await _redacted_value(receipt.result)
    output = _bounded(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))
    return {"output": output, "receipt": {"effect_id": receipt.effect_id, "state": receipt.state,
                                          "output_digest": receipt.output_digest}}


async def _request_inference(jobs, run, candidate) -> dict:
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.llm_runtime import stream_completion_with_fallback
    from src.model_fabric.caller_context import build_canonical_inference_context
    from src.model_fabric.remote_inference_admission import bind_remote_inference_receipt
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
    from config.settings import settings
    route = INFERENCE_ROUTES[candidate["purpose"]]
    remaining = run.deadline_at.replace(tzinfo=run.deadline_at.tzinfo or timezone.utc).timestamp() - time.time()
    if remaining <= 0:
        raise NativeServiceBlocked("native_original_attempt_changed")
    if AuthorityGrant.MODEL_INFERENCE.value not in _job_grants(run):
        raise NativeServiceBlocked("native_inference_grant_missing")
    principal = TrustPrincipal(principal_id=run.owner_principal_id, principal_type=PrincipalType.OPERATOR,
                               grants=(AuthorityGrant.MODEL_INFERENCE,), session_id=run.session_id,
                               job_id=run.run_identity, operator_session_id=run.operator_session_id)
    # The broker keys a job-bound operation as ``remote:<job_id>`` (stable across restarts).
    operation_id = "cordis-inference:" + run.run_identity
    # Outbound content is Vault-redacted (fail closed) before it can reach a provider.
    messages = [{"role": item["role"], "content": await _redacted(item["content"])} for item in candidate["messages"]]
    owner, mode = run.owner_principal_id, _approval_mode(run)
    if _cordis_inflight.get(owner, 0) >= CORDIS_INFERENCE_PER_OWNER:
        raise NativeServiceBlocked("cordis_inference_capacity")
    parts: list[str] = []
    tokens = None
    try:
        # The slot is taken inside the try and always released in its finally.
        _cordis_inflight[owner] = _cordis_inflight.get(owner, 0) + 1
        tokens = set_runtime_context(run.session_id, mode, trust_principal=principal)
        from src.model_fabric.retirement import OPENROUTER_RETIRED_REASON, inactive_route_reason, openrouter_retired
        from src.llm_runtime import _near_tee_runtime_controls
        # ADR-035: a usable NEAR TEE text slot serves both purposes through the
        # same broker and ledger; provider identity is not part of the contract.
        near_controls = _near_tee_runtime_controls(route)
        if near_controls is None and openrouter_retired():
            # No NEAR TEE route: name the stable cause instead of a generic
            # block, with the same precedence Settings and verticals use
            # (revoked egress -> ``provider_policy_revoked``, then the slot's
            # own reason, then ``openrouter_retired``/``no_active_provider``).
            raise NativeServiceBlocked(inactive_route_reason(route) or OPENROUTER_RETIRED_REASON)
        if near_controls is not None and candidate["max_tokens"] > near_controls["output_limit"]:
            # Named, not a generic route block: the request asks for more
            # output than the operator's NEAR TEE slot allows.
            raise NativeServiceBlocked("inference_max_tokens_exceeds_route")
        try:
            from dataclasses import replace
            from src.model_fabric.configuration import read_model_fabric_configuration
            if near_controls is not None:
                from src.model_fabric.near_tee import NEAR_TEE_BILLING_LOOKUP_SECONDS
                # The slot timeout plus room for the best-effort billing
                # lookup (deadline sizing only, never a denial, #1284).
                timeout_seconds = near_controls["timeout_seconds"] + NEAR_TEE_BILLING_LOOKUP_SECONDS
            else:
                setup = read_model_fabric_configuration().openrouter_setup
                if setup is None:
                    raise PermissionError("no operator inference route")
                timeout_seconds = setup.timeout_seconds
            # The route's latency bound is the operator setup's; the job's original deadline still cuts it.
            context = build_canonical_inference_context(route, payload=messages, output_tokens=candidate["max_tokens"],
                timeout_seconds=timeout_seconds, principal=principal, session_id=run.session_id,
                job_id=run.run_identity, request_id=operation_id, streaming=True, redaction_applied=True)
            context = replace(context, deadline_at=min(context.deadline_at, time.time() + remaining))
        except (PermissionError, ValueError) as exc:
            raise NativeServiceBlocked("inference_route_unavailable") from exc
        with bind_remote_inference_receipt(repository=jobs, job_id=run.run_identity, owner=run.lease_owner,
                                           fencing_token=run.fencing_token):
            from contextlib import aclosing
            async with aclosing(stream_completion_with_fallback(messages, settings.model_temperature, candidate["max_tokens"],
                                                                route, context, request_id=operation_id)) as stream:
                async for delta in stream:
                    parts.append(delta)
                    if sum(len(part.encode()) for part in parts) > MAX_OUTPUT_BYTES:
                        raise NativeServiceBlocked("inference_output_oversize")
    except NativeServiceBlocked:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        from src.llm_runtime import ProviderProfileConfigurationError
        from src.model_fabric.contracts import NoCompliantModelRouteError
        from src.model_fabric.gpu_admission import GpuAdmissionUncertainError
        if isinstance(exc, (NoCompliantModelRouteError, ProviderProfileConfigurationError)):
            raise NativeServiceBlocked("inference_route_unavailable") from exc
        if isinstance(exc, GpuAdmissionUncertainError):
            raise NativeServiceBlocked("inference_cost_unresolved") from exc
        raise NativeServiceBlocked("inference_request_failed") from exc
    finally:
        _cordis_inflight[owner] -= 1
        if not _cordis_inflight[owner]:
            _cordis_inflight.pop(owner)
        if tokens is not None:
            reset_runtime_context(tokens)
    text = await _redacted("".join(parts))
    snapshot = await jobs.inference_accounting_snapshot(job_id=run.run_identity)
    usage = [{key: row.get(key) for key in ("operation_id", "state", "reserved_microusd", "charged_microusd", "runtime_path")}
             for row in snapshot.get("operations", []) if row.get("operation_id") == "remote:" + run.run_identity]
    return {"output": text, "frames": _frames(text), "usage": usage, "route": route}


# ---------------------------------------------------------------- callback owner

async def dispatch_governed(dispatcher, frame, payload, scope):
    """intent (writer) -> governed effect -> sealed result (writer), each fenced."""
    method = frame["method"]
    jobs = dispatcher.jobs
    if method != scope.binding.origin_method:
        raise NativeServiceBlocked("native_method_candidate_not_bound")
    if method == "connections.invokeBoundAdapter":
        # Bound Gmail/Calendar adapters (#1092) run through their own owners.
        from .bound_adapters import dispatch_adapter
        return await dispatch_adapter(dispatcher, frame, payload, scope)
    async with jobs._session() as db:
        await _writer(db)
        run, _, _ = await dispatcher.current(db, scope, method)
        if run.job_kind != GOVERNED_JOB_KIND:
            raise NativeServiceBlocked("native_task_candidate_not_bound")
        candidate = _run_candidate(run)
        context = read_context(run)
        if payload != wire_inputs(run.run_identity, method) or candidate["method"] != method:
            raise NativeServiceBlocked("native_governed_reference_not_bound")
        if context["operations"] or context["result"] is not None:
            # An interrupted effect stays an unresolved intent; it is never re-executed.
            raise NativeServiceBlocked("native_governed_replay_denied")
        # Benign denials are no-effect blocks decided before any intent is written.
        from src.security.trust_contract import AuthorityGrant
        if method == "capabilities.invoke":
            # Policy is rechecked at effect time.
            recheck_capability(candidate)
            if AuthorityGrant.CAPABILITY_EXECUTE.value not in _job_grants(run):
                raise NativeServiceBlocked("native_capability_grant_missing")
        else:
            if AuthorityGrant.MODEL_INFERENCE.value not in _job_grants(run):
                raise NativeServiceBlocked("native_inference_grant_missing")
            if _cordis_inflight.get(run.owner_principal_id, 0) >= CORDIS_INFERENCE_PER_OWNER:
                raise NativeServiceBlocked("cordis_inference_capacity")
        context["operations"].append({"op": "intent", "method": method, "call_ref": frame["request_id"], "no_learning": True})
        # The intent is also an effect receipt, so stale-lease recovery classifies an
        # interrupted call as an unresolved external effect instead of a clean failure.
        intent = {"effect_id": "cordis-governed:" + run.run_identity, "receipt_kind": "effect",
                  "effect_type": "cordis_governed_" + method.split(".")[0], "status": "intent",
                  "target_path": "cordis-governed:" + method, "target_digest": run.input_digest,
                  "recorded_at": datetime.now(timezone.utc).isoformat(), "fencing_token": run.fencing_token,
                  "details": {"no_learning": True}}
        await cas_run(db, run, checkpoint_context_json=_canonical(context),
                      effect_receipts_json=_append_receipt(run.effect_receipts_json, intent, key="effect_id"))
        await db.commit()
        await db.refresh(run)
    if method == "capabilities.invoke":
        outcome = await _invoke_capability(run, candidate)
        result = succeeded(method, {"receipt_ref": "cordis-capability:" + hashlib.sha256(
            outcome["receipt"]["effect_id"].encode()).hexdigest()[:48], "artifact_refs": []})
    else:
        outcome = await _request_inference(jobs, run, candidate)
        output_digest = hashlib.sha256(outcome["output"].encode()).hexdigest()
        result = succeeded(method, {"receipt_ref": "cordis-inference:" + run.run_identity[-40:],
                                    "output_ref": "cordis-output:" + output_digest[:48]})
    async with jobs._session() as db:
        await _writer(db)
        # Late or revoked: a changed attempt, deadline or authority never seals output.
        run, _, _ = await dispatcher.current(db, scope, method)
        context = read_context(run)
        if len(context["operations"]) != 1 or context["operations"][0]["call_ref"] != frame["request_id"]:
            raise NativeServiceBlocked("native_governed_operation_changed")
        output_digest = hashlib.sha256(outcome["output"].encode()).hexdigest()
        context["operations"][0].update(op="settled", result_digest=_digest(result))
        context["result"] = {"result_digest": _digest(result), "payload": result, "outcome": outcome, "no_learning": True}
        now = datetime.now(timezone.utc).isoformat()
        readback = {"effect_id": "cordis-governed:" + run.run_identity, "receipt_kind": "readback",
                    "effect_type": "cordis_governed_" + method.split(".")[0], "status": "succeeded",
                    "target_path": "cordis-output:" + output_digest, "content_sha256": output_digest,
                    "target_digest": output_digest, "verified_at": now, "recorded_at": now,
                    "readback_id": "cordis-governed-readback:" + run.run_identity, "reconciled": True,
                    "reconciliation_status": "resolved", "fencing_token": run.fencing_token,
                    "details": {"verified": True, "no_learning": True}}
        effects = [item for item in json.loads(run.effect_receipts_json or "[]")
                   if not (isinstance(item, dict) and item.get("effect_id") == readback["effect_id"])]
        await cas_run(db, run, checkpoint_context_json=_canonical(context), effect_receipts_json=_canonical([*effects, readback]))
        await db.commit()
    return result


# ---------------------------------------------------------------- Python owners

def assert_governed_echo(run, observed: dict) -> None:
    """The child's answer must equal the governed job's sealed result.

    Governed jobs seal a plain digest of their wire result; the keyed read-result
    MAC of #1100 belongs to native read jobs only (``service_artifacts.assert_child_echo``).
    """
    sealed = read_context(run)["result"]
    if type(sealed) is not dict or sealed.get("result_digest") != _digest(observed):
        raise NativeServiceBlocked("native_child_result_mismatch")


async def _execute_governed(*, operator, candidate: dict, idempotency_key: str, host=None, jobs=None,
                            extra_authority: dict | None = None, admission_authority_check=None) -> dict:
    from .bridge import HostBlocked, cordis_host, select_composition_host
    from .service_jobs import _block, _jobs, admit_service_job, claim_service_job, open_invocation
    host = host or select_composition_host(override=cordis_host)
    jobs = _jobs(jobs)
    candidate = validate_governed_candidate(candidate)
    method = candidate["method"]
    if (
        not host.admitting
        or host.reviewed is None
        or not callable(getattr(host, "request_service", None))
    ):
        raise NativeServiceBlocked("native_governed_host_unavailable")
    job, replayed = await admit_service_job(operator=operator, origin_method=method, native_branch="governed",
                                            candidate=candidate, idempotency_key=idempotency_key,
                                            reviewed_composition=host.reviewed, jobs=jobs,
                                            extra_authority=extra_authority,
                                            admission_authority_check=admission_authority_check)
    if job["status"] != "accepted":
        # An exact retry reuses the original job; it never re-executes.
        return {"job": job, "replayed": True, "memory_status": "no_learning"}
    owner, fence = await claim_service_job(job, host=host, jobs=jobs)
    scope = await open_invocation(job_id=job["job_id"], owner=owner, fence=fence, host=host,
                                  admission_replayed=replayed, candidate=candidate, jobs=jobs)
    try:
        result = await host.request_service(method, wire_inputs(job["job_id"], method), original_scope=scope)
        if result["status"] != "succeeded":
            raise NativeServiceBlocked(result["reason_code"])
        async with jobs._session() as db:
            run = await jobs._fetch(db, job["job_id"])
            assert_governed_echo(run, result)
            sealed = read_context(run)["result"]
        completed = await jobs.transition_job(job["job_id"], "succeeded", owner=owner, fencing_token=fence,
            result={"no_learning": True, "method": method, "sealed_result_digest": sealed["result_digest"]},
            result_summary="Cordis governed " + method + " completed by its Python owner; no_learning")
        # Only Python-owned values leave: the sealed result, bounded redacted output and usage receipt.
        done = {"job": completed, "result": sealed["payload"], **sealed["outcome"], "replayed": False,
                "memory_status": "no_learning"}
        if method == "connections.invokeBoundAdapter":
            from .bound_adapters import take_result
            # The labelled plaintext reaches this Python caller once, in memory only.
            done["adapter_result"] = take_result(job["job_id"])
        return done
    except (NativeServiceBlocked, HostBlocked) as exc:
        reason = getattr(exc, "reason_code", None) or "native_governed_host_unavailable"
        await _block(jobs, scope, reason)
        raise NativeServiceBlocked(reason) from exc
    except asyncio.CancelledError:
        # A cancelled owner never leaves a claimed job running: any intent and
        # unknown cost stay recorded on the blocked job for reconciliation.
        await asyncio.shield(_block(jobs, scope, "native_governed_cancelled"))
        raise
    except Exception as exc:
        await _block(jobs, scope, "native_governed_failed")
        raise NativeServiceBlocked("native_governed_failed") from exc
    finally:
        if method == "connections.invokeBoundAdapter":
            # A failed adapter call never leaves its plaintext behind in memory.
            from .bound_adapters import take_result
            take_result(job["job_id"])


async def execute_native_capability(*, operator, capability_id: str, arguments: dict, idempotency_key: str,
                                    host=None, jobs=None) -> dict:
    descriptor = capability_descriptors().get(capability_id)
    if descriptor is None:
        raise NativeServiceBlocked("native_capability_unknown")
    candidate = {"schema_version": 1, "method": "capabilities.invoke", "capability_id": capability_id,
                 "version": descriptor["version"], "arguments": arguments, "arguments_digest": _digest(arguments)}
    return await _execute_governed(operator=operator, candidate=candidate, idempotency_key=idempotency_key, host=host, jobs=jobs)


async def execute_native_connection_operation(*, operator, operation: str, arguments: dict, idempotency_key: str,
                                             admitted_by: str | None = None, host=None, jobs=None) -> dict:
    """One bound adapter operation (#1092). The send is admitted only by its authenticated route."""
    from .bound_adapters import SEND_OPERATION, SEND_ROUTE_SCOPE, purge_cordis_mail_results
    from .bound_adapters import validate_arguments as validate_adapter_arguments
    from .service_jobs import _jobs
    if (operation == SEND_OPERATION) != (admitted_by == SEND_ROUTE_SCOPE):
        raise NativeServiceBlocked("native_adapter_send_route_required" if operation == SEND_OPERATION
                                   else "native_adapter_scope_changed")
    arguments = validate_adapter_arguments(operation, arguments)
    # #1333: the operation's capability seam decides inside the governed job's
    # admission insert; the entry check is only a fast-fail that writes nothing.
    from .bound_adapters import operation_admission_check, require_operation_seam
    require_operation_seam(operation)
    try:
        # Lazy retention sweep (bounded, this owner only); the scheduler sweeps periodically too.
        from src.work_board.contracts import WorkBoardOwner
        await purge_cordis_mail_results(owner=WorkBoardOwner(principal_id=operator.principal.principal_id,
                                                             session_id=operator.session_id))
    except Exception:
        logging.getLogger(__name__).warning("Cordis mail result retention sweep deferred", exc_info=True)
    candidate = {"schema_version": 1, "method": "connections.invokeBoundAdapter", "operation": operation,
                 "arguments": arguments, "arguments_digest": _digest(arguments)}
    return await _execute_governed(operator=operator, candidate=candidate, idempotency_key=idempotency_key, host=host,
                                   jobs=_jobs(jobs), extra_authority={"adapter_scope": {"operation": operation,
                                                                                        "admitted_by": admitted_by}},
                                   admission_authority_check=operation_admission_check(operation))


async def execute_native_inference(*, operator, purpose: str, messages: list[dict], max_tokens: int, idempotency_key: str,
                                   host=None, jobs=None) -> dict:
    candidate = {"schema_version": 1, "method": "inference.request", "purpose": purpose, "messages": messages,
                 "max_tokens": max_tokens}
    return await _execute_governed(operator=operator, candidate=candidate, idempotency_key=idempotency_key, host=host, jobs=jobs)
