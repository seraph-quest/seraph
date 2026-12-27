"""The process-state registry (#1223): every module-level mutable in src.

``tests/test_process_state_registry.py`` keeps the keys equal to what
``tests.support.process_state.scan_source_state`` finds, so a new
module-level mutable object fails the guard until it is registered here.

Each entry names the scanned kind and one strategy:

``RESTORE``
    Snapshot before every test and restore after it (the default). See
    ``process_state.Restore`` for what that means per kind.
``Owned()``
    Restore, and fail the test that left the binding replaced (a seam with
    its own install/restore API).
``Reset("module:function")``
    Call a reset function after every test.
``Shared("reason")``
    Deliberately shared by every test in the process. The reason must say
    why sharing cannot carry one test's state into another.

The autouse ``isolated_process_state`` fixture in the root conftest applies
the registry to every test.
"""
from tests.support.process_state import Entry, Owned, Restore, Reset, Shared

RESTORE = Restore()

PROCESS_STATE: dict[str, Entry] = {
    # ── container ─────────────────────────────────────────
    "src.agent.context_window:_summary_cache": Entry("container", RESTORE),
    "src.agent.specialists:DOMAIN_TOOLS": Entry("container", RESTORE),
    "src.api.observer:_empty_poll_audited_at": Entry("container", RESTORE),
    "src.api.workflows:_REPO_CHANGE_INFLIGHT_TASKS": Entry("container", RESTORE),
    "src.approval.runtime:_CAPABILITY_APPROVAL_RECEIPTS": Entry("container", RESTORE),
    "src.audit.runtime:_deferred_audit_logged_at": Entry("container", RESTORE),
    "src.audit.runtime:_integration_timeout_state": Entry("container", RESTORE),
    "src.auth.middleware:_MCP_SERVE_REVOKED_DIGESTS": Entry("container", RESTORE),
    "src.auth.middleware:_MCP_SERVE_REVOKED_IDS": Entry("container", RESTORE),
    "src.auth.middleware:_MCP_SERVE_TOKENS": Entry("container", RESTORE),
    "src.auth.middleware:_MCP_SERVE_VAULT_SNAPSHOT": Entry("container", RESTORE),
    "src.auth.service:_AUTH_TOUCH_LOCKS": Entry("container", RESTORE),
    "src.auth.service:_LOCAL_ROOT_LOCKS": Entry("container", RESTORE),
    "src.auth.service:_LOGIN_ATTEMPTS": Entry("container", RESTORE),
    "src.browser.task_lane:_QUARANTINED_LANES": Entry("container", RESTORE),
    "src.connectors.credentials:_REFRESH_LOCKS": Entry("container", RESTORE),
    "src.db.engine:_STATE_GATE": Entry("container", RESTORE),
    "src.db.engine:_MAINTENANCE_CONTROL_OPEN": Entry("container", RESTORE),
    "src.db.engine:_write_end_waiters": Entry("container", Shared(
        "keyed weakly by a task holding a write; each future is popped and resolved when that task's "
        "write ends or the task finishes, so no test waits on another test's entry")),
    "src.db.engine:_tasks_holding_write": Entry("container", Shared(
        "keyed weakly by the asyncio task holding an open write transaction; an entry ends with that "
        "transaction's commit, rollback or checkin, or with its task, so no test sees another test's entry")),
    "src.evolution.engine:_EVOLUTION_TARGET_LOCKS": Entry("container", RESTORE),
    "src.execution.process_isolation:_cache": Entry("container", Shared(
        "#1103 probe posture keyed by the bwrap digest, runtime identity and hidden paths; a test that needs "
        "another posture patches the probe or clears the cache, never relies on a cached entry")),
    "src.execution.process_isolation:_help_cache": Entry("container", Shared(
        "#1103 bwrap --help flag set per resolved binary path; a pure function of that binary")),
    "src.execution.process_seatbelt:_probe_cache": Entry("container", Shared(
        "#1129 macOS probe posture keyed by the sandbox-exec digest, runtime identity and hidden paths; "
        "cleared with process_isolation.clear_probe_cache, never relied on across tests")),
    "src.execution.repo_isolation:_cache": Entry("container", RESTORE),
    "src.execution.repo_isolation:_userns_flag_cache": Entry("container", RESTORE),
    "src.extensions.capability_execution:_JOURNAL_LOCKS": Entry("container", RESTORE),
    "src.extensions.capability_execution:_workspace_hosts": Entry("container", RESTORE),
    "src.extensions.telegram_live_service:_LIVE_STATE": Entry("container", RESTORE),
    "src.guardian.opportunity_runtime:_executions": Entry("container", RESTORE),
    "src.integrations.calendar_controls:_CONTROL_LOCKS": Entry("container", RESTORE),
    "src.integrations.calendar_reschedule_runtime:_active_workers": Entry("container", RESTORE),
    "src.integrations.mail_reply_runtime:_active_workers": Entry("container", RESTORE),
    "src.llm_runtime:_runtime_request_contacts": Entry("container", RESTORE),
    "src.llm_runtime:_runtime_request_deadlines": Entry("container", RESTORE),
    "src.llm_runtime:_runtime_requests": Entry("container", RESTORE),
    "src.llm_runtime:_target_feedback": Entry("container", RESTORE),
    "src.llm_runtime:_unhealthy_targets": Entry("container", RESTORE),
    "src.memory.control:_PROVIDER_QUARANTINES": Entry("container", RESTORE),
    "src.memory.flush:_inflight_flush_fingerprints": Entry("container", RESTORE),
    "src.memory.flush:_last_flushed_session_fingerprints": Entry("container", RESTORE),
    "src.memory.local_onnx_embedder:_cached_sessions": Entry("container", RESTORE),
    "src.memory.near_embedding_reindex:_runners": Entry("container", RESTORE),
    "src.memory.providers:_REGISTERED_MEMORY_PROVIDER_ADAPTERS": Entry("container", RESTORE),
    "src.memory.snapshots:_SESSION_BOUNDED_SNAPSHOT_CACHE": Entry("container", RESTORE),
    "src.memory.task_lessons:_AUTOMATIC_CALLBACKS": Entry("container", RESTORE),
    "src.memory.task_lessons:_AUTOMATIC_IO": Entry("container", RESTORE),
    "src.model_fabric.caller_context:CANONICAL_ROUTE_SPECS": Entry("container", RESTORE),
    "src.model_fabric.near_attestation_evidence:_ATTESTATION_ROUTE_CACHE": Entry("container", RESTORE),
    "src.model_fabric.runtime_status:_LATEST_BY_RUNTIME_PATH": Entry("container", RESTORE),
    "src.observer.screenshot_folder_source:_PERSISTENCE_STATS": Entry("container", RESTORE),
    "src.runtime_plugins.agent_turns:_admitting_turns": Entry("container", RESTORE),
    "src.runtime_plugins.application:_COMPOSING": Entry("container", RESTORE),
    "src.runtime_plugins.bound_adapters:_handoff": Entry("container", RESTORE),
    "src.runtime_plugins.composition:PLUGIN_CONFIG_FIELDS": Entry("container", RESTORE),
    "src.runtime_plugins.cutover:_MANIFEST": Entry("container", RESTORE),
    "src.runtime_plugins.cutover:_retirement": Entry("container", RESTORE),
    "src.runtime_plugins.capability_seams:_SEAMS": Entry("container", RESTORE),
    "src.runtime_plugins.governed_services:_cordis_inflight": Entry("container", RESTORE),
    "src.runtime_plugins.worker:_CURRENT": Entry("container", RESTORE),
    "src.scheduler.jobs.research_dossier_daily:_DELEGATED_GRANTS": Entry(
        "container",
        Reset("src.scheduler.jobs.research_dossier_daily:reset_dossier_schedule_grants"),
    ),
    "src.scheduler.job_status:_legacy_folded": Entry("container", RESTORE),
    "src.utils.background:_tasks": Entry("container", RESTORE),
    "src.utils.background:_threads": Entry("container", RESTORE),
    "src.vault.refs:_issued_refs": Entry("container", RESTORE),
    "src.work_board.channel_capture:_LIVE_SOURCE_FRAMES": Entry("container", RESTORE),
    "src.work_board.dispatcher:_ACTIVE_WORKER_TASKS": Entry("container", RESTORE),
    "src.work_board.document_channel_ingest:_ACTIVE_SOURCE_CLAIMS": Entry("container", RESTORE),
    "src.work_board.general_task_runtime_artifacts:_CANCEL_OUTPUT_WITNESSES": Entry("container", RESTORE),
    "src.workflows.delegation_contracts:_EVIDENCE_SOURCES": Entry("container", RESTORE),
    "src.workflows.general_task_guard:_LIVE_NATIVE_JOURNALS": Entry("container", RESTORE),
    "src.workflows.general_task_guard:_STAGED_NATIVE_JOURNALS": Entry("container", RESTORE),
    "src.workflows.inference_ledger:_running_pass": Entry("container", RESTORE),
    "src.workflows.inference_ledger:_checked_revision": Entry("container", RESTORE),
    "src.workflows.native_software_engineering:_NATIVE_EXECUTIONS": Entry("container", RESTORE),
    "src.workflows.proactive_research:_TELEGRAM_DELIVERY_LOCKS": Entry("container", RESTORE),
    "src.workflows.repair_capacity:_QUARANTINED_LANES": Entry("container", RESTORE),
    "src.workflows.repo_repair_source:_COMPLETION_APPENDS": Entry("container", RESTORE),
    "src.workflows.repo_repair_source:_COMPLETION_APPEND_STAGES": Entry("container", RESTORE),
    "src.workflows.repo_repair_source:_PUBLICATION_WITNESSES": Entry("container", RESTORE),
    "src.workflows.repo_repair_source_recovery:_APPEND_STAGES": Entry("container", RESTORE),
    "src.workflows.repo_repair_source_recovery:_COMPLETIONS": Entry("container", RESTORE),
    "src.workflows.repo_repair_source_recovery:_FENCES": Entry("container", RESTORE),
    "src.workflows.repo_repair_source_recovery:_KNOWNPOST_STAGES": Entry("container", RESTORE),
    "src.workflows.repo_repair_source_recovery:_STOP_COMPLETIONS": Entry("container", RESTORE),
    "src.workflows.repo_repair_stop:_ISSUED": Entry("container", RESTORE),
    "src.workflows.repo_repair_stop:_STAGED": Entry("container", RESTORE),
    "src.workflows.repo_repair_stop:_UNCERTAINTY": Entry("container", RESTORE),
    "src.workflows.selected_context_runtime:_publications": Entry("container", RESTORE),
    "src.workflows.specialist_delegation:_PUBLICATIONS": Entry("container", RESTORE),
    "src.workflows.specialist_lifecycle:_WAIT_SOURCES": Entry("container", RESTORE),
    # ── rebound ───────────────────────────────────────────
    "src.agent.context_window:_encoding_failure_logged": Entry("rebound", RESTORE),
    # #1211: the supervisor's plugin-tree channel, detached once per worker; tests that detach it restore it.
    "src.runtime_plugins.tree_channel:_inherited": Entry("rebound", RESTORE),
    "src.execution.process_isolation:EMPTY_ALLOWLIST": Entry("singleton", Shared(
        "#1130 slice 3 the empty operator allow-list: a frozen dataclass of empty tuples, never mutated")),
    "src.execution.process_isolation:_libc": Entry("rebound", Shared(
        "#1103 the process's own libc handle for the openat2 syscall, loaded once; holds no test input")),
    "src.execution.seatbelt_supervisor:_libc": Entry("rebound", Shared(
        "#1129 the process's own libproc handle (macOS), loaded once; holds no test input")),
    "src.execution.seatbelt_supervisor:_sandbox": Entry("rebound", Shared(
        "#1129 the process's own libsandbox handle for sandbox_check (macOS), loaded once; holds no test input")),
    "src.agent.context_window:completion_with_fallback_sync": Entry("rebound", RESTORE),
    "src.api.desktop_control:_service_holder": Entry("rebound", RESTORE),
    "src.api.extension_metadata:_pending": Entry("rebound", RESTORE),
    "src.auth.service:_auth_touch_retry_after": Entry("rebound", RESTORE),
    "src.execution.repo_supervisor:CANCELLED": Entry("rebound", RESTORE),
    "src.execution.repo_supervisor:ISOLATION": Entry("rebound", RESTORE),
    "src.execution.tool_package_supervisor:CANCELLED": Entry("rebound", RESTORE),
    "src.llm_runtime:_model_fabric_receipt_hooks": Entry("rebound", RESTORE),
    "src.llm_runtime:_model_fabric_streaming_transport": Entry("rebound", RESTORE),
    "src.memory.embedder:_LOAD_EVENT_EMITTED": Entry("rebound", RESTORE),
    "src.memory.embedder:_metadata": Entry("rebound", RESTORE),
    "src.memory.embedder:_metadata_profile_hash": Entry("rebound", RESTORE),
    "src.memory.local_onnx_embedder:_test_backend": Entry("rebound", RESTORE),
    "src.memory.vector_store:_db": Entry("rebound", RESTORE),
    "src.model_fabric.configuration:_openrouter_route_revoke_status": Entry("rebound", RESTORE),
    "src.model_fabric.near_attestation_evidence:_CACHE_EPOCH": Entry("rebound", RESTORE),
    "src.native_tools.loader:_discovered_tools": Entry("rebound", RESTORE),
    "src.runtime_plugins.documents:_read_provider": Entry("rebound", RESTORE),
    "src.runtime_plugins.managed_serving:_listener": Entry("rebound", RESTORE),
    "src.runtime_plugins.profiles:_booted": Entry("rebound", RESTORE),
    "src.scheduler.engine:_scheduler": Entry("rebound", RESTORE),
    "src.scheduler.engine:_scheduler_loop": Entry("rebound", RESTORE),
    "src.skills.loader:_loaded_skills": Entry("rebound", RESTORE),
    "src.tools.governed_write_tools:_write_executor": Entry("rebound", RESTORE),
    "src.vault.crypto:_fernet": Entry("rebound", RESTORE),
    "src.workspace.production:_RUNTIME_OWNER_DEPTH": Entry("rebound", RESTORE),
    # Installed per test by the conftest's ``isolate_inference_broker``, which
    # restores it; a test that installs its own and keeps it fails.
    "src.model_fabric.remote_inference_admission:_process_broker": Entry("rebound", Owned()),
    # The clock seam (#1225): a test that leaves a FakeClock installed fails.
    "src.utils.clock:_clock": Entry("rebound", Owned()),
    # Restart-recovery crash points (#1063): tests install a hook with
    # ``crashpoints.installed``; one that leaves it installed fails.
    "src.execution.crashpoints:_HOOK": Entry("rebound", Owned()),
    # ── primitive ─────────────────────────────────────────
    "src.api.calendar:_CALENDAR_CONNECTION_CREATE_LOCK": Entry("primitive", RESTORE),
    "src.runtime_plugins.application:_COMPOSING_LOCK": Entry("primitive", RESTORE),
    "src.api.calendar:_CALENDAR_CONSENT_CREATE_LOCK": Entry("primitive", RESTORE),
    "src.api.calendar_reschedule:_IMPORT_LOCK": Entry("primitive", RESTORE),
    "src.api.extension_metadata:_lock": Entry("primitive", RESTORE),
    "src.api.extensions:_EXTENSION_EFFECT_LOCK": Entry("primitive", RESTORE),
    "src.api.mail:_MAIL_CONNECTION_CREATE_LOCK": Entry("primitive", RESTORE),
    "src.api.mail:_MAIL_CONSENT_CREATE_LOCK": Entry("primitive", RESTORE),
    "src.api.model_fabric_settings:_MANUAL_CANARY_LOCK": Entry("primitive", RESTORE),
    "src.approval.runtime:_CAPABILITY_APPROVAL_RECEIPTS_LOCK": Entry("primitive", RESTORE),
    "src.audit.runtime:_integration_timeout_lock": Entry("primitive", RESTORE),
    "src.auth.middleware:_MCP_SERVE_TOKENS_LOCK": Entry("primitive", RESTORE),
    "src.auth.service:_AUTH_TOUCH_LOCKS_GUARD": Entry("primitive", RESTORE),
    "src.auth.service:_BOOTSTRAP_ENCODE_SEMAPHORE": Entry("primitive", RESTORE),
    "src.auth.service:_BOOTSTRAP_WRITE_LOCK": Entry("primitive", RESTORE),
    "src.auth.service:_VERIFY_LIMIT": Entry("primitive", RESTORE),
    "src.browser.pinned_transport:_BLOCKING_FUTURES_LOCK": Entry("primitive", Shared(
        "taken briefly by the process-lifetime browser transport workers' done callbacks, which may finish "
        "a timed-out call during a later test; it guards only per-request pending sets")),
    "src.browser.pinned_transport:_BLOCKING_TRANSPORT_EXECUTOR": Entry("primitive", Shared(
        "the process-wide two-slot blocking transport lane by design; a caller that times out cancels "
        "its queued work, and a call already running is bounded by its own OS/library timeout")),
    "src.evolution.engine:_EVOLUTION_TARGET_LOCKS_GUARD": Entry("primitive", RESTORE),
    "src.execution.process_isolation:_cache_lock": Entry("primitive", RESTORE),
    "src.execution.process_seatbelt:_probe_lock": Entry("primitive", RESTORE),
    "src.execution.repo_isolation:_cache_lock": Entry("primitive", RESTORE),
    "src.extensions.capability_execution:_JOURNAL_LOCKS_GUARD": Entry("primitive", RESTORE),
    "src.extensions.capability_execution:_workspace_hosts_lock": Entry("primitive", RESTORE),
    "src.observer.delivery:_BUNDLE_DELIVERY_LOCK": Entry("primitive", RESTORE),
    "src.integrations.calendar_controls:_CONTROL_LOCKS_GUARD": Entry("primitive", RESTORE),
    "src.llm_runtime:_runtime_request_lock": Entry("primitive", RESTORE),
    "src.llm_runtime:_target_feedback_lock": Entry("primitive", RESTORE),
    "src.llm_runtime:_target_health_lock": Entry("primitive", RESTORE),
    "src.memory.embedder:_metadata_lock": Entry("primitive", RESTORE),
    "src.memory.flush:_inflight_flush_guard": Entry("primitive", RESTORE),
    "src.memory.local_onnx_embedder:_loader_lock": Entry("primitive", RESTORE),
    "src.memory.near_embedding_reindex:_STATE_LOCK": Entry("primitive", RESTORE),
    "src.memory.vector_store:_db_lock": Entry("primitive", RESTORE),
    "src.memory.vector_store:_write_lock": Entry("primitive", RESTORE),
    "src.model_fabric.configuration:_policy_publication_lock": Entry("primitive", RESTORE),
    "src.model_fabric.configuration:_OWN_SERVER_ENDPOINT_LOCK": Entry("primitive", RESTORE),
    "src.model_fabric.effective_policy:configuration_mutation_lock": Entry("primitive", RESTORE),
    "src.model_fabric.near_attestation_evidence:_ATTESTATION_CACHE_LOCK": Entry("primitive", RESTORE),
    "src.model_fabric.runtime_status:_LOCK": Entry("primitive", RESTORE),
    "src.observer.insight_queue:insight_queue": Entry("primitive", RESTORE),
    "src.observer.native_notification_queue:native_notification_queue": Entry("primitive", RESTORE),
    "src.observer.screenshot_folder_source:_SCAN_LOCK": Entry("primitive", RESTORE),
    "src.profile.service:_SOUL_PROJECTION_LOCK": Entry("primitive", RESTORE),
    "src.scheduler.background_inference:_lock": Entry("primitive", RESTORE),
    "src.scheduler.jobs.research_dossier_daily:_GRANT_LOCK": Entry("primitive", RESTORE),
    "src.execution.agent_network_allowlist:_lock": Entry("primitive", RESTORE),
    "src.scheduler.jobs.screenshot_folder_analysis:_ANALYSIS_LOCK": Entry("primitive", RESTORE),
    "src.scheduler.jobs.screenshot_folder_analysis:_EMPTY_BACKLOG_AUDIT_STATE": Entry(
        "container",
        Reset("src.scheduler.jobs.screenshot_folder_analysis:reset_empty_backlog_audit_throttle"),
    ),
    "src.scheduler.jobs.screenshot_folder_ingest:_INGEST_LOCK": Entry("primitive", RESTORE),
    "src.vault.refs:_lock": Entry("primitive", RESTORE),
    "src.workflows.native_software_engineering:_NATIVE_EXECUTION_LOCK": Entry("primitive", RESTORE),
    "src.utils.background:_threads_lock": Entry("primitive", RESTORE),
    "src.workflows.inference_ledger:_pass_lock": Entry("primitive", RESTORE),
    # ── singleton ─────────────────────────────────────────
    "src.agent.session:session_manager": Entry("singleton", RESTORE),
    "src.agent.team_runner:team_run_manager": Entry("singleton", RESTORE),
    "src.api.calendar:repository": Entry("singleton", RESTORE),
    "src.api.mail:repository": Entry("singleton", RESTORE),
    "src.api.work_board:repository": Entry("singleton", RESTORE),
    "src.approval.grant_scopes:session_low_risk_grant_store": Entry(
        "singleton",
        Reset("src.approval.grant_scopes:reset_session_low_risk_grant_store"),
    ),
    "src.approval.repository:approval_repository": Entry("singleton", RESTORE),
    "src.audit.repository:audit_repository": Entry("singleton", RESTORE),
    "src.auth.coach_phone:_POLICY": Entry("singleton", Shared(
        "#1478 the coach phone ingress policy: a frozen dataclass of tuple allow-lists, assigned once "
        "at import and never mutated, carrying no per-test state")),
    "src.browser.live_runtime:live_browser_runtime": Entry(
        "singleton",
        Reset("src.browser.live_runtime:reset_live_browser_runtime"),
    ),
    "src.browser.sessions:browser_session_runtime": Entry("singleton", RESTORE),
    "src.browser.sessions:profiled_interaction_sessions": Entry("singleton", RESTORE),
    "src.connectors.gmail_provider:gmail_mail_provider": Entry("singleton", RESTORE),
    "src.connectors.calendar_provider:calendar_provider": Entry("singleton", RESTORE),
    "src.connectors.github_provider:github_provider": Entry("singleton", RESTORE),
    "src.connectors.forgejo_provider:forgejo_provider": Entry("singleton", RESTORE),
    # The original producer's weak-keyed maps keep each value on its key, so an
    # entry dies with its key and a cycle through values is ordinary garbage.
    # They no longer need the per-test reset #1457 added: a regression is
    # caught by tests/test_repo_original_producer_lifetime.py, not hidden.
    "src.execution.repo_original_producer:_COMMANDS": Entry("singleton", RESTORE),
    "src.execution.repo_original_producer:_ENABLED_SERVICES": Entry("singleton", RESTORE),
    "src.execution.repo_original_producer:_LIVE_COMPLETIONS": Entry("singleton", RESTORE),
    "src.execution.repo_original_producer:_OWNERS": Entry("singleton", RESTORE),
    "src.execution.repo_original_producer:_PHYSICAL_COMPLETIONS": Entry("singleton", RESTORE),
    "src.execution.repo_original_producer:_PHYSICAL_GROUPS": Entry("singleton", RESTORE),
    "src.execution.repo_original_producer:_PHYSICAL_SCOPES": Entry("singleton", RESTORE),
    "src.execution.repo_original_producer:_READIES": Entry("singleton", RESTORE),
    "src.execution.repo_restart_reconciler:repo_restart_reconciler": Entry("singleton", RESTORE),
    "src.extensions.browser_providers:_LOCAL_PROVIDER_ENTRY": Entry("singleton", RESTORE),
    "src.extensions.capability_execution:capability_execution_host": Entry("singleton", RESTORE),
    "src.extensions.github_followthrough:github_followthrough_service": Entry("singleton", RESTORE),
    "src.extensions.registry:extension_registry": Entry("singleton", RESTORE),
    "src.extensions.telegram_transport:default_telegram_transport": Entry("singleton", RESTORE),
    "src.goals.repository:goal_repository": Entry("singleton", RESTORE),
    "src.goals.standing_contracts:standing_goal_service": Entry("singleton", RESTORE),
    "src.guardian.feedback:guardian_feedback_repository": Entry("singleton", RESTORE),
    "src.guardian.goal_discovery:goal_discovery_service": Entry("singleton", RESTORE),
    "src.guardian.goal_programmes:goal_programme_service": Entry("singleton", RESTORE),
    "src.guardian.source_watch:source_watch_service": Entry("singleton", RESTORE),
    "src.integrations.forgejo_controls:forgejo_service": Entry("singleton", RESTORE),
    "src.integrations.moltbook_controls:moltbook_service": Entry("singleton", RESTORE),
    "src.memory.repository:memory_repository": Entry("singleton", RESTORE),
    "src.memory.snapshots:CHAT_PREFIX_SNAPSHOT_BUDGETS": Entry("singleton", Shared(
        "immutable frozen dataclass of static chat-prefix snapshot budget constants; never mutated")),
    "src.memory.task_methods:current_method": Entry("singleton", RESTORE),
    "src.model_fabric.caller_context:_SPECIALIST_ROUTE_SPEC": Entry("singleton", RESTORE),
    "src.model_fabric.gpu_admission:gpu_admission_broker": Entry("singleton", RESTORE),
    "src.model_fabric.local_model_pack:local_model_pack_manager": Entry(
        "singleton",
        Reset("src.model_fabric.local_model_pack:reset_local_model_pack_manager"),
    ),
    "src.model_fabric.near_tee_catalog:near_tee_catalog_refresher": Entry("singleton", RESTORE),
    "src.model_fabric.repository:model_fabric_repository": Entry("singleton", RESTORE),
    "src.nodes.desktop_rpc_relay:desktop_rpc_relay": Entry(
        "singleton",
        Reset("src.nodes.desktop_rpc_relay:reset_desktop_rpc_relay"),
    ),
    "src.observer.local_capture_upload:upload_rate_limiter": Entry("singleton", RESTORE),
    "src.observer.manager:context_manager": Entry("singleton", RESTORE),
    "src.observer.screen_repository:screen_observation_repo": Entry("singleton", RESTORE),
    "src.observer.user_state:user_state_machine": Entry("singleton", RESTORE),
    "src.operator.home_projection:home_projection": Entry("singleton", RESTORE),
    "src.runbooks.manager:runbook_manager": Entry("singleton", RESTORE),
    "src.runtime_plugins.bridge:cordis_host": Entry("singleton", RESTORE),
    "src.runtime_plugins.native_host:native_host": Entry("singleton", RESTORE),
    "src.runtime_plugins.cutover:legacy_turns": Entry("singleton", RESTORE),
    "src.runtime_plugins.lifecycle:runtime_lifecycle": Entry("singleton", RESTORE),
    "src.runtime_plugins.documents:documents_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.interfaces:interface_gate": Entry("singleton", RESTORE),
    "src.runtime_plugins.adapters:adapter_gate": Entry("singleton", RESTORE),
    "src.runtime_plugins.browser_seam:browser_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.sandbox_seam:sandbox_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.repository_seam:repository_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.external_adapters:external_adapters_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.mail_seam:mail_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.calendar_seam:calendar_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.github_seam:github_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.connectors_seam:connectors_seam": Entry("singleton", RESTORE),
    "src.runtime_plugins.coach_seam:coach_seam": Entry("singleton", RESTORE),
    "src.scheduler.connection_manager:ws_manager": Entry("singleton", RESTORE),
    "src.scheduler.scheduled_jobs:scheduled_job_repository": Entry("singleton", RESTORE),
    "src.skills.manager:skill_manager": Entry("singleton", RESTORE),
    "src.starter_packs.manager:starter_pack_manager": Entry("singleton", RESTORE),
    "src.tools.governed_write_tools:governed_draft_store": Entry(
        "singleton",
        Reset("src.tools.governed_write_tools:reset_governed_write_state"),
    ),
    "src.tools.mcp_manager:mcp_manager": Entry("singleton", RESTORE),
    "src.tools.process_tools:list_processes": Entry("singleton", RESTORE),
    "src.tools.process_tools:process_runtime_manager": Entry("singleton", RESTORE),
    "src.tools.process_tools:read_process_output": Entry("singleton", RESTORE),
    "src.tools.process_tools:run_command": Entry("singleton", RESTORE),
    "src.tools.process_tools:start_process": Entry("singleton", RESTORE),
    "src.tools.process_tools:stop_process": Entry("singleton", RESTORE),
    "src.tools.scheduled_job_tools:manage_scheduled_job": Entry("singleton", RESTORE),
    "src.tools.skill_read_tool:skill_read": Entry("singleton", RESTORE),
    "src.tools.todo_tool:todo": Entry("singleton", RESTORE),
    "src.tools.tool_search_tool:tool_search": Entry("singleton", RESTORE),
    "src.vault.repository:vault_repository": Entry("singleton", RESTORE),
    "src.voice.client:voice_service_client": Entry("singleton", RESTORE),
    "src.browser.dedicated_profile:dedicated_browser_profile_service": Entry(
        "singleton",
        Reset("src.browser.dedicated_profile:reset_dedicated_browser_profile_service"),
    ),
    "src.browser.phone_handoff:browser_phone_handoff_service": Entry(
        "singleton",
        Reset("src.browser.phone_handoff:reset_browser_phone_handoff_service"),
    ),
    "src.work_board.dispatcher:_dispatcher": Entry("singleton", RESTORE),
    "src.work_board.historical_method:historical_method_service": Entry("singleton", RESTORE),
    "src.workflows.durable_state:workflow_state_repository": Entry("singleton", RESTORE),
    "src.workflows.job_runtime:durable_job_repository": Entry("singleton", RESTORE),
    "src.workflows.manager:workflow_manager": Entry("singleton", RESTORE),
    "src.workflows.procedure_v2_runtime:procedure_v2_runtime": Entry("singleton", RESTORE),
    "src.workflows.production_workflow_guarantees:production_workflow_guarantee_repository": Entry("singleton", RESTORE),
    "src.workflows.routines:routine_service": Entry("singleton", RESTORE),
    # ── cache ─────────────────────────────────────────────
    "src.agent.context_window:_load_encoding": Entry("cache", Shared("tiktoken encoding table loaded once; immutable and independent of any test input")),
    "src.browser.forgejo_form_grammar:manifest": Entry("cache", Shared("parses a checked-in JSON file next to the module; no test writes that file")),
    # Cleared per test: a run that timed out under load must not stand for every later test.
    "src.cockpit.post_dp_operator_debugging_recovery:_strategy_claim_scan_command_evidence": Entry("cache", Reset(
        "src.cockpit.post_dp_operator_debugging_recovery:_strategy_claim_scan_command_evidence.cache_clear")),
    "src.extensions.safe_browser_computer_use:_load_receipt_artifact": Entry("cache", Shared("reads one checked-in receipt artifact; no test writes it")),
    "src.extensions.safe_browser_computer_use:_receipt_artifact_ids": Entry("cache", Shared("derived from the checked-in receipt artifact; callers only read the set")),
    "src.extensions.safe_browser_computer_use:_receipt_artifact_records": Entry("cache", Shared("derived from the checked-in receipt artifact; callers only read the mapping")),
    "src.extensions.safe_browser_computer_use:receipt_artifact_security_scan": Entry("cache", Shared("derived from the checked-in receipt artifact; pure")),
    "src.workspace.state_registry:_agent_access_registry": Entry("cache", Shared("keyed by the resolved workspace root; each test has its own root and the registry depends only on the root")),
    "src.workspace.state_registry:_agent_protected_paths": Entry("cache", Shared("keyed by the resolved workspace root; derived from _agent_access_registry")),
}

__all__ = ["PROCESS_STATE", "Reset"]
