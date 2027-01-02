"""Metadata registry for bundled native tools.

Native tools have static entries here. Workflow metadata remains dynamic and is
resolved through the workflow manager when requested.
"""

from dataclasses import dataclass

TOOL_NAME_ALIASES: dict[str, str] = {
    "shell_execute": "execute_code",
}


@dataclass(frozen=True)
class ToolDescriptor:
    """Typed descriptor for a bundled native tool with fail-closed defaults."""

    name: str
    description: str
    policy_modes: tuple[str, ...]
    execution_boundaries: tuple[str, ...]
    read_only: bool = False
    approval_behavior: str | None = None
    risk_level: str | None = None
    sensitive_arguments: tuple[str, ...] = ()


_EXECUTION_PROFILES: dict[str, dict] = {
    "workspace_read": {
        "operation_modes": ["inspect"],
        "session_model": "stateless_workspace_call",
        "persistence": "audit_receipt_only",
        "recovery_actions": ["retry_after_path_correction"],
        "artifact_contract": {"outputs": ["file_text"], "receipt_required": True},
        "provider_health": {"provider": "local_workspace", "state": "ready"},
        "interactive_controls": ["inspect"],
    },
    "workspace_write": {
        "operation_modes": ["mutate"],
        "session_model": "stateless_workspace_call",
        "persistence": "workspace_file_plus_audit_receipt",
        "recovery_actions": ["restore_from_receipt_hash", "retry_after_path_correction"],
        "artifact_contract": {"outputs": ["file_write_receipt"], "receipt_required": True},
        "provider_health": {"provider": "local_workspace", "state": "ready"},
        "interactive_controls": ["inspect", "approve"],
    },
    "workspace_patch": {
        "operation_modes": ["preview", "mutate"],
        "session_model": "stateless_workspace_call",
        "persistence": "workspace_file_plus_diff_receipt",
        "recovery_actions": ["preview", "apply", "guarded_reapply", "retry_after_occurrence_mismatch"],
        "artifact_contract": {
            "outputs": ["unified_diff", "before_after_hashes", "rollback_hint"],
            "receipt_required": True,
        },
        "provider_health": {"provider": "local_workspace", "state": "ready"},
        "interactive_controls": ["inspect", "approve", "repair", "compare"],
    },
    "sandbox": {
        "operation_modes": ["execute", "inspect"],
        "session_model": "ephemeral_sandbox_call",
        "persistence": "stdout_stderr_exit_receipt",
        "recovery_actions": ["retry_with_bounded_input", "inspect_error"],
        "artifact_contract": {"outputs": ["stdout", "stderr", "exit_code"], "receipt_required": True},
        "provider_health": {"provider": "snekbox", "state": "configured_by_runtime"},
        "interactive_controls": ["inspect", "approve"],
    },
    "process": {
        "operation_modes": ["execute", "stream", "background"],
        "session_model": "session_scoped_process_group",
        "persistence": "process_handle_plus_stream_receipts",
        "recovery_actions": ["read_output", "stop", "retry", "repair_command"],
        "artifact_contract": {"outputs": ["stdout", "stderr", "exit_code", "process_id"], "receipt_required": True},
        "provider_health": {"provider": "managed_process_runtime", "state": "policy_gated"},
        "interactive_controls": ["inspect", "approve", "pause", "stop", "retry", "repair"],
    },
    "browser": {
        "operation_modes": ["navigate", "extract", "snapshot"],
        "session_model": "session_scoped_browser_provider",
        "persistence": "audit_receipt_and_optional_snapshot",
        "recovery_actions": ["retry_navigation", "inspect_snapshot", "repair_selector"],
        "artifact_contract": {"outputs": ["html_text", "screenshot_ref", "browser_receipt"], "receipt_required": True},
        "provider_health": {"provider": "playwright_or_configured_browser_provider", "state": "policy_gated"},
        "interactive_controls": ["inspect", "approve", "pause", "retry"],
    },
    "external_http": {
        "operation_modes": ["fetch"],
        "session_model": "stateless_external_request",
        "persistence": "response_receipt",
        "recovery_actions": ["retry", "inspect_redirect_block"],
        "artifact_contract": {"outputs": ["status", "headers", "truncated_body"], "receipt_required": True},
        "provider_health": {"provider": "httpx_connector", "state": "ssrf_guarded"},
        "interactive_controls": ["inspect", "approve"],
    },
}


def canonical_tool_name(tool_name: str) -> str:
    """Return the canonical runtime tool name for a tool or legacy alias."""
    return TOOL_NAME_ALIASES.get(tool_name, tool_name)


TOOL_METADATA: dict[str, dict] = {
    "document_build": {
        "description": "Render the exact reviewed private document locally",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["owner_private_read", "local_compute", "owner_private_artifact_write"],
    },
    "document_prepare": {
        "description": "Prepare exact owner-selected document citations locally",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["owner_private_read", "local_compute"],
    },
    # Phase 1 tools
    "web_search": {
        "description": "Search the web for information",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
    },
    "read_file": {
        "description": "Read a file from the workspace",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["workspace_read"],
        "execution": _EXECUTION_PROFILES["workspace_read"],
    },
    "write_file": {
        "description": "Write content to a file",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["workspace_write"],
        "execution": _EXECUTION_PROFILES["workspace_write"],
    },
    "preview_workspace_patch": {
        "description": "Preview a bounded workspace text replacement with diff and rollback hashes",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["workspace_read"],
        "execution": _EXECUTION_PROFILES["workspace_patch"],
    },
    "apply_workspace_patch": {
        "description": "Apply a bounded workspace text replacement with diff receipt and rollback hashes",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["workspace_read", "workspace_write"],
        "execution": _EXECUTION_PROFILES["workspace_patch"],
    },
    "fill_template": {
        "description": "Fill a text template with values",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["local_compute"],
        "read_only": True,
    },
    "view_soul": {
        "description": "View the soul file",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_read"],
    },
    "update_soul": {
        "description": "Update a section of the soul file",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "create_goal": {
        "description": "Create a new goal",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "update_goal": {
        "description": "Update an existing goal",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "get_goals": {
        "description": "List goals",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_read"],
        "read_only": True,
    },
    "get_goal_progress": {
        "description": "Get goal progress dashboard",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_read"],
        "read_only": True,
    },
    "coach_search_records": {
        "description": "Search the user's saved Coach journal records",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_read"],
    },
    "coach_save_pain": {
        "description": "Save a Coach pain reflection entry",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "coach_save_issue": {
        "description": "Log an open issue in the Coach Issue Log",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "coach_save_principle": {
        "description": "Draft an if-then principle in the Coach journal",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "coach_save_decision": {
        "description": "Draft a falsifiable decision with confidence % in the Coach journal",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "coach_save_self_image": {
        "description": "Draft a self-image statement in the Coach journal",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "coach_save_win": {
        "description": "Save a concrete win as Coach evidence",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "coach_log_exercise": {
        "description": "Log a daily Coach mental or reflection exercise",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    "coach_keep_draft": {
        "description": "Confirm and keep a drafted Coach principle, decision, or self-image",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["guardian_state_write"],
    },
    # Phase 2 tools
    "execute_code": {
        "description": "Execute bounded code in a sandboxed environment",
        "policy_modes": ["full"],
        "execution_boundaries": ["sandbox_execution"],
        "execution": _EXECUTION_PROFILES["sandbox"],
    },
    "delegate_task": {
        "description": "Delegate a bounded subtask to a specialist runtime",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["delegation"],
    },
    "clarify": {
        "description": "Request a missing input from the user before continuing",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["conversation"],
    },
    "todo": {
        "description": "Manage the current session's persisted task list",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["conversation_state"],
    },
    "session_search": {
        "description": "Search prior session history for bounded relevant snippets",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["conversation_history_read"],
        "read_only": True,
    },
    "unfold_context_span": {
        "description": "List folded context spans or losslessly unfold a folded span in the current session",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["conversation_history_read"],
        "read_only": True,
    },
    "get_scheduled_jobs": {
        "description": "List persisted scheduled jobs and their runtime status",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["automation_state"],
        "read_only": True,
    },
    "manage_scheduled_job": {
        "description": "Create, update, pause, resume, or delete persisted scheduled jobs",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["automation_state"],
    },
    "run_command": {
        "description": "Run an approved workspace-scoped command inside the runtime container",
        "policy_modes": ["full"],
        "execution_boundaries": ["container_process_execution", "workspace_scoped_paths"],
        "execution": _EXECUTION_PROFILES["process"],
    },
    "start_process": {
        "description": "Start an approved workspace-scoped background process inside the runtime container",
        "policy_modes": ["full"],
        "execution_boundaries": ["container_process_management", "background_execution", "session_process_partition"],
        "approval_behavior": "always",
        "execution": _EXECUTION_PROFILES["process"],
    },
    "list_processes": {
        "description": "List background processes started through the runtime process manager",
        "policy_modes": ["full"],
        "execution_boundaries": ["container_process_read", "session_process_partition"],
        "execution": _EXECUTION_PROFILES["process"],
    },
    "read_process_output": {
        "description": "Read recent stdout/stderr output for a managed background process",
        "policy_modes": ["full"],
        "execution_boundaries": ["container_process_read", "session_process_partition"],
        "execution": _EXECUTION_PROFILES["process"],
    },
    "stop_process": {
        "description": "Stop a managed background process inside the runtime container",
        "policy_modes": ["full"],
        "execution_boundaries": ["container_process_management", "session_process_partition"],
        "execution": _EXECUTION_PROFILES["process"],
    },
    "browse_webpage": {
        "description": "Browse and extract content from a webpage",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
        "execution": _EXECUTION_PROFILES["browser"],
    },
    "browser_session": {
        "description": "Manage structured browser sessions, page refs, live navigation, and interactive snapshots for the current session",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
        "execution": _EXECUTION_PROFILES["browser"],
    },
    "browser_interact": {
        "description": "Execute an approval-gated interactive action (click, fill, type, select) on a live browser session",
        "policy_modes": ["balanced", "full"],
        "approval_behavior": "always",
        "execution_boundaries": ["external_interaction", "browser_mutation"],
        "execution": _EXECUTION_PROFILES["browser"],
    },
    "http_request": {
        "description": "Fetch an HTTP resource through the packaged request connector",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
        "execution": _EXECUTION_PROFILES["external_http"],
    },
    "source_capabilities": {
        "description": "Inspect the provider-neutral source access surfaces available to the current runtime",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
    },
    "github_recent_activity": {
        "description": "Read recent GitHub commits, pull requests, reviews, and issues from the operator's connected GitHub Activity source",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
    },
    "github_repo_summary": {
        "description": "Summarize recently active GitHub repositories and activity counts for the connected operator",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
    },
    "collect_source_evidence": {
        "description": "Collect normalized evidence through provider-neutral source contracts",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
    },
    "plan_source_review": {
        "description": "Plan a provider-neutral source review routine from the currently available adapters",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
    },
    "plan_source_mutation": {
        "description": "Plan a connector-backed typed mutation path with explicit approval and audit scope",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
    },
    "execute_source_mutation": {
        "description": "Execute a bounded connector-backed typed mutation with explicit approval and audit scope",
        "policy_modes": ["full"],
        "execution_boundaries": ["external_mcp", "authenticated_external_source", "connector_mutation"],
    },
    "plan_source_report": {
        "description": "Plan a provider-neutral source report plus an optional authenticated publication path",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["external_read"],
    },
    "propose_capability_evolution": {
        "description": "Generate a review candidate for a declarative skill, runbook, starter pack, or prompt pack",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["workspace_write", "local_compute"],
    },
    # Work-board worker controls are visible to the governed runtime only when
    # the server injects an active task/attempt/fence context.
    "work_board_show": {
        "description": "Inspect the server-bound operator work-board task and attempt",
        "policy_modes": ["full"],
        "execution_boundaries": ["work_board_worker"],
    },
    "work_board_heartbeat": {
        "description": "Heartbeat the server-bound operator work-board attempt lease",
        "policy_modes": ["full"],
        "execution_boundaries": ["work_board_worker"],
    },
    "work_board_comment": {
        "description": "Add bounded progress to the server-bound operator work-board task",
        "policy_modes": ["full"],
        "execution_boundaries": ["work_board_worker"],
    },
    "work_board_block": {
        "description": "Report a bounded block for the server-bound operator work-board attempt",
        "policy_modes": ["full"],
        "execution_boundaries": ["work_board_worker"],
    },
    "work_board_request_review": {
        "description": "Request operator review for the server-bound work-board attempt",
        "policy_modes": ["full"],
        "execution_boundaries": ["work_board_worker"],
    },
    "work_board_request_completion": {
        "description": "Request completion verification for the server-bound work-board attempt",
        "policy_modes": ["full"],
        "execution_boundaries": ["work_board_worker"],
    },
    # Vault tools
    "store_secret": {
        "description": "Store an encrypted secret in the vault",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["secret_management"],
        # #1096: per-argument sensitivity. A sensitive argument's value is sealed at the
        # agent loop's tool-call choke point and reaches only the tool itself.
        "sensitive_arguments": ["value"],
    },
    "get_secret": {
        "description": "Legacy raw-secret retrieval stub; returns a scoped-ref migration denial",
        "policy_modes": ["full"],
        "execution_boundaries": ["secret_ref_migration"],
    },
    "get_secret_ref": {
        "description": "Create an opaque scoped reference for a secret",
        "policy_modes": ["full"],
        "execution_boundaries": ["secret_injection"],
    },
    "list_secrets": {
        "description": "List secret keys stored in the vault",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["secret_management"],
    },
    "delete_secret": {
        "description": "Delete a secret from the vault",
        "policy_modes": ["full"],
        "execution_boundaries": ["secret_management"],
    },
    "tool_search": {
        "description": "Search and activate deferred Seraph tools on demand",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["local_compute"],
    },
    "skill_read": {
        "description": "Load full SKILL.md instructions for an active skill on demand",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["local_compute"],
        "read_only": True,
    },
    # P2 personal ops and memory tools
    "memory_search": {
        "description": "Search canonical memory (facts, episodes, and approved memories) using hybrid FTS5 retrieval",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["memory_read"],
    },
    "memory_propose_fact": {
        "description": "Propose a sourced entity fact for operator review without writing canonical memory silently",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["memory_proposal"],
    },
    "mail_list_connections": {
        "description": "List the operator's Gmail connections, label counts, and active read-consent status without contacting Gmail",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["connector_state_read"],
        "read_only": True,
    },
    "mail_list_messages": {
        "description": "List metadata for locally bound Gmail messages under active read consent without contacting Gmail",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["connector_state_read"],
        "read_only": True,
    },
    "calendar_list_connections": {
        "description": "List the operator's Google Calendar connections and active read-consent status without contacting Google",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["connector_state_read"],
        "read_only": True,
    },
    "calendar_list_events": {
        "description": "List metadata for locally bound Google Calendar events under active read consent without contacting Google",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["connector_state_read"],
        "read_only": True,
    },
    "forgejo_connection_status": {
        "description": "Inspect the operator's Forgejo connection and consent status without contacting Forgejo",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["connector_state_read"],
        "read_only": True,
    },
    "telegram_status": {
        "description": "Inspect Telegram pairing, consent, transport mode, and recent outbox states",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["connector_state_read"],
        "read_only": True,
    },
    "telegram_queue_message": {
        "description": "Queue an outbound Telegram message for the paired operator chat (always requires approval)",
        "policy_modes": ["full"],
        "approval_behavior": "always",
        "execution_boundaries": ["external_send_queue"],
    },
    # P3 routines, source watches, and governed schedules read tools
    "routine_list": {
        "description": "List the operator's Guardian routines and current lifecycle states (read-only)",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["routine_state_read"],
        "read_only": True,
    },
    "source_watch_list": {
        "description": "List the operator's Guardian source watches and latest run status (read-only)",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["routine_state_read"],
        "read_only": True,
    },
    "governed_schedule_list": {
        "description": "List the operator's governed schedule bindings and latest occurrence status (read-only)",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["schedule_state_read"],
        "read_only": True,
    },
    # P4 screen artifact and document build read tools
    "screen_artifact_list": {
        "description": "List recent preserved screen capture artifacts without leaking host paths",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["local_state_read"],
        "read_only": True,
    },
    "document_build_list": {
        "description": "List the signed-in operator's private document build records and states",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["owner_private_read"],
        "read_only": True,
    },
    # P6 multi-device mesh tools
    "device_mesh_list": {
        "description": "List paired devices, liveness status, platform, and advertised MCP servers (read-only)",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["local_compute"],
        "read_only": True,
    },
    "node_invoke": {
        "description": "Invoke a configured MCP tool on a specific paired mesh node with exact-digest approval governance",
        "policy_modes": ["balanced", "full"],
        "approval_behavior": "never",
        "execution_boundaries": ["node_mesh_dispatch", "external_mcp"],
    },
    # Release 3 S2 governed write bus tools (#1683, ADR-044)
    "draft_external_action": {
        "description": "Create a local-only draft and exact ActionApprovalCard for an external write without provider contact",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["local_draft_only"],
    },
    "list_pending_action_cards": {
        "description": "List pending or approved-unconsumed ActionApprovalCard records for the active operator session",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["approval_state_read"],
        "read_only": True,
    },
    "execute_approved_action": {
        "description": "Consume an exact operator-approved ActionApprovalCard once and execute with readback receipt",
        "policy_modes": ["balanced", "full"],
        "risk_level": "high",
        # Exact SHA-256 digest-bound approval is enforced fail-closed inside execute_approved_action
        # via approval_repository.consume_exact_in_session (no second blind approval prompt).
        "approval_behavior": "never",
        "execution_boundaries": ["external_write", "exact_approval_consume"],
    },
    # ADR-044 SESSION_LOW_RISK native tools
    "create_local_draft": {
        "description": "Create a local-only unsent draft (action_kind=local_unsent_draft, risk_tier=low_risk_reversible)",
        "policy_modes": ["safe", "balanced", "full"],
        "risk_level": "low",
        "approval_behavior": "never",
        "execution_boundaries": ["local_draft_only"],
    },
    "append_local_note": {
        "description": "Append bounded UTF-8 text (<=32 KiB) to a .md/.txt file inside settings.note_vault_root",
        "policy_modes": ["safe", "balanced", "full"],
        "risk_level": "low",
        "approval_behavior": "never",
        "execution_boundaries": ["bounded_local_note_append"],
    },
    # Entity Wiki read-only native tools (#1313)
    "wiki_search": {
        "description": "Search the authenticated operator's owner-scoped Entity Wiki pages (read-only)",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["memory_read"],
        "read_only": True,
    },
    "wiki_get_page": {
        "description": "Read one owner-scoped Entity Wiki Markdown page with citations and graph edges (read-only)",
        "policy_modes": ["safe", "balanced", "full"],
        "execution_boundaries": ["memory_read"],
        "read_only": True,
    },
    # Trace-to-SKILL.md review draft tool (#1321)
    "propose_skill_draft_from_trace": {
        "description": "Create an operator-reviewable PENDING_REVIEW SKILL.md draft from a completed trace (never auto-activates)",
        "policy_modes": ["balanced", "full"],
        "execution_boundaries": ["workspace_write", "local_compute"],
    },
}


def get_tool_metadata(tool_name: str) -> dict | None:
    """Get metadata for a bundled native tool or a derived workflow tool."""
    metadata = TOOL_METADATA.get(canonical_tool_name(tool_name))
    if metadata is not None:
        return metadata
    try:
        from src.workflows.manager import workflow_manager

        return workflow_manager.get_tool_metadata(tool_name)
    except Exception:
        return None


def get_tool_descriptor(tool_name: str) -> ToolDescriptor | None:
    """Return a typed descriptor for a bundled native tool (fail-closed read_only=False)."""
    if not isinstance(tool_name, str) or not tool_name.strip():
        return None
    canonical = canonical_tool_name(tool_name)
    metadata = TOOL_METADATA.get(canonical)
    if metadata is None:
        return None
    return ToolDescriptor(
        name=canonical,
        description=str(metadata.get("description", "")),
        policy_modes=tuple(str(item) for item in metadata.get("policy_modes", ())),
        execution_boundaries=tuple(str(item) for item in metadata.get("execution_boundaries", ())),
        read_only=metadata.get("read_only") is True,
        approval_behavior=(
            str(metadata["approval_behavior"])
            if metadata.get("approval_behavior") is not None
            else None
        ),
        risk_level=str(metadata["risk_level"]) if metadata.get("risk_level") is not None else None,
        sensitive_arguments=tuple(str(item) for item in metadata.get("sensitive_arguments", ())),
    )


def _tool_wrapper_blocks_read_only(tool: object) -> bool:
    """Return True (fail closed) if any layer in a tool wrapper chain disqualifies parallel read-only execution."""
    current: object | None = tool
    seen: set[int] = set()
    max_depth = 12
    for _ in range(max_depth):
        if current is None:
            return False
        if id(current) in seen:
            return True
        seen.add(id(current))
        name = getattr(current, "name", "")
        if isinstance(name, str) and name.startswith("mcp_"):
            return True
        if getattr(current, "seraph_sensitive_arguments", None):
            return True
        if getattr(current, "seraph_source_context", None) is not None:
            return True
        if getattr(current, "force_approval", None) is True:
            return True
        ro_flag = getattr(current, "seraph_read_only", None)
        if ro_flag is not None and ro_flag is not True:
            return True
        current = getattr(current, "wrapped_tool", None)
    # Fail closed if the wrapper chain exceeds max_depth.
    return current is not None


def is_tool_read_only(tool_name: str, *, tool: object | None = None) -> bool:
    """Strictly fail-closed check: True only for verified bundled read-only native tools.

    Unknown tools, workflow tools, MCP tools, sensitive-argument tools, and tools
    requiring approval always return ``False``. Self-declared ``seraph_read_only=True``
    on unregistered tools is never trusted.
    """
    if not isinstance(tool_name, str) or not tool_name.strip():
        return False
    canonical = canonical_tool_name(tool_name)
    if canonical in {"final_answer", "delegate_task"} or canonical.startswith("mcp_"):
        return False
    descriptor = get_tool_descriptor(canonical)
    if descriptor is None or descriptor.read_only is not True:
        return False
    if (
        descriptor.approval_behavior not in (None, "never")
        or descriptor.risk_level == "high"
        or descriptor.policy_modes == ("full",)
        or descriptor.sensitive_arguments
    ):
        return False
    if tool is not None and _tool_wrapper_blocks_read_only(tool):
        return False
    return True


def get_all_metadata() -> dict[str, dict]:
    """Return a copy of all bundled native tool metadata."""
    return TOOL_METADATA.copy()


def __getattr__(name: str):
    # Keep metadata imports free of runtime construction and circular imports.
    if name == "ToolRegistry":
        from src.native_tools.task_adapters import ToolRegistry
        return ToolRegistry
    raise AttributeError(name)
