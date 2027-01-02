import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = REPO_ROOT / ".env.dev"
# Names the dotenv file this process loads. Unset keeps the historical
# default (``REPO_ROOT/.env.dev``); an empty value loads no file; any other
# value is the path to load. The compose files and the dev launcher do not set
# it; the native production host (``manage.sh -e prod host``, #1138) sets it
# empty so a checkout's ``.env.dev`` never reaches a production backend. The
# test suite sets it empty so an operator's live configuration never enters a
# test.
SETTINGS_ENV_FILE_ENV = "SERAPH_SETTINGS_ENV_FILE"


def resolve_settings_env_file(environ: Mapping[str, str] | None = None) -> Path | None:
    """Return the dotenv file this process's settings load, or ``None``."""
    selected = (os.environ if environ is None else environ).get(SETTINGS_ENV_FILE_ENV)
    if selected is None:
        return DEFAULT_ENV_FILE
    if selected == "":
        return None
    return Path(selected)


RepoSandboxExecutorKind = Literal["local", "docker_rootless", "docker_rootful"]


class RuntimeCompositionMode(StrEnum):
    """ADR-026 D3 runtime composition host mode (#1622).

    ``native`` boots the two-tier Python + Rust composition host without
    requiring Node.js or a built ``runtime/cordis`` package.
    ``cordis_legacy`` keeps the deprecated Node.js Cordis child host available
    for explicit legacy opt-in and migration compatibility tests.
    """

    NATIVE = "native"
    CORDIS_LEGACY = "cordis_legacy"


class RepoSandboxSettings(BaseModel):
    """Operator-owned configuration for the governed repository executor.

    The worker receives none of these values. They are consumed only by the
    trusted backend executor. Local is the usable CPU-host default; Docker
    selectors remain blocked until their daemon/image prerequisites are proven.
    """

    executor_kind: RepoSandboxExecutorKind = "local"
    enabled: bool = False
    docker_socket: str = ""
    worker_image_digest: str = ""
    profile: Literal["repo-python-pytest-v1", "repo-node24-npm-v1", "repo-python-pytest-publication-v1"] = "repo-python-pytest-v1"
    node_runtime_path: str = ""
    max_files: int = 2000
    max_directories: int = 500
    max_depth: int = 16
    max_snapshot_bytes: int = 64 * 1024 * 1024
    max_file_bytes: int = 2 * 1024 * 1024
    max_patch_bytes: int = 1 * 1024 * 1024
    max_output_bytes: int = 16 * 1024 * 1024
    max_stream_bytes: int = 1 * 1024 * 1024
    max_wall_seconds: int = 180
    max_cpu_seconds: int = 120
    max_memory_bytes: int = 512 * 1024 * 1024
    max_pids: int = 64
    # Refuse to run repository commands when the OS sandbox (#1065) is not
    # available. When false, the posture and approval say "NOT ISOLATED".
    require_isolation: bool = False

    model_config = {"extra": "forbid"}


class Settings(BaseSettings):
    openrouter_api_key: str = ""
    # Active inference policy.  A blank upstream allow-list intentionally keeps
    # paid dispatch blocked until the operator has selected approved upstreams
    # in the model-fabric settings surface.
    openrouter_provider_only: bool = True
    openrouter_allow_fallbacks: bool = False
    openrouter_require_parameters: bool = True
    openrouter_data_collection: str = "deny"
    openrouter_allowed_upstreams: str = ""
    openrouter_zero_data_retention: bool = False
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    default_model: str = "openrouter/anthropic/claude-sonnet-4"
    llm_api_key: str = ""
    llm_api_base: str = "https://openrouter.ai/api/v1"
    llm_provider_profiles: str = ""  # JSON object of named provider/operator profiles
    fallback_model: str = ""
    fallback_models: str = ""  # comma-separated ordered fallback chain
    fallback_llm_api_key: str = ""
    fallback_llm_api_base: str = ""
    runtime_profile_preferences: str = ""  # semicolon-separated runtime_path=profile_a|profile_b entries
    runtime_model_overrides: str = ""  # comma-separated runtime_path=model or runtime_path=profile:model entries
    runtime_fallback_overrides: str = ""  # semicolon-separated runtime_path=model_a|model_b entries
    runtime_policy_intents: str = ""  # semicolon-separated runtime_path=intent_a|intent_b entries
    runtime_policy_requirements: str = ""  # semicolon-separated runtime_path=intent_a|intent_b entries that become hard requirements when compliant targets exist
    runtime_policy_scores: str = ""  # semicolon-separated runtime_path=intent_a:weight|intent_b:weight entries
    runtime_max_cost_tier: str = ""  # semicolon-separated runtime_path=low|medium|high entries
    runtime_max_latency_tier: str = ""  # semicolon-separated runtime_path=low|medium|high entries
    runtime_task_class: str = ""  # semicolon-separated runtime_path=task_class entries
    runtime_max_budget_class: str = ""  # semicolon-separated runtime_path=low|medium|high entries
    provider_capability_overrides: str = ""  # semicolon-separated model_or_glob=capability_a|capability_b entries
    provider_cost_tiers: str = ""  # semicolon-separated model_or_glob=low|medium|high entries
    provider_latency_tiers: str = ""  # semicolon-separated model_or_glob=low|medium|high entries
    provider_task_classes: str = ""  # semicolon-separated model_or_glob=task_class entries
    provider_budget_classes: str = ""  # semicolon-separated model_or_glob=low|medium|high entries
    llm_target_cooldown_seconds: int = 300  # temporarily deprioritize failed LLM targets across requests
    model_temperature: float = 0.7
    model_max_tokens: int = 4096
    agent_max_steps: int = 10
    debug: bool = False
    database_echo: bool = False
    workspace_dir: str = "/app/data"

    # Single-operator authentication. Authentication is activated when a
    # credential is configured and is mandatory in production. The explicit
    # test bypass is accepted only when deployment_environment is ``test``.
    deployment_environment: str = "development"
    operator_auth_secret: str = ""
    operator_auth_secret_hash: str = ""
    # Secret material for the local adopted-capability journal MAC. Keep this
    # separate from the auth cookie secret when possible; the hash form is
    # accepted for deployments that only provision a verifier-like secret.
    capability_journal_secret: str = ""
    capability_journal_secret_hash: str = ""
    operator_auth_cookie_name: str = "seraph_operator_session"
    operator_auth_cookie_secure: bool = False
    operator_auth_idle_seconds: int = 3600
    operator_auth_absolute_seconds: int = 86400
    operator_auth_allowed_hosts: str = "localhost,127.0.0.1,test"
    operator_auth_allowed_origins: str = "http://localhost:3001,http://127.0.0.1:3001"
    operator_auth_trusted_proxy_ips: str = ""
    operator_auth_allow_unauthenticated_tests: bool = False
    operator_auth_backend_workers: int = 1
    operator_auth_revocation_poll_seconds: float = 2.0
    # Opt-in local single-operator mode without a password (#1161). Startup
    # refuses it unless DEPLOYMENT_ENVIRONMENT=development, no operator
    # secret/hash is configured, and the backend binds loopback only. Every
    # request is still checked for a loopback peer plus allowed Host/Origin.
    # Any local process or page that passes those checks has operator
    # authority; never enable it on a shared or remotely reachable host.
    operator_auth_local_no_login: bool = False
    # The host the backend listener binds. The managed local launcher exports
    # it beside its ``--host`` argument; local no-login mode refuses to start
    # unless it names a loopback address.
    backend_bind_host: str = ""
    # Native host production (#1138): ``manage.sh -e prod host`` sets
    # ``native``. The backend then refuses /api and /ws requests that did not
    # arrive through the loopback HTTPS ingress (``https_ingress_required``).
    seraph_host_mode: str = ""
    # Management-only boot (#1210): the managed launcher sets the typed reason
    # when the reviewed Cordis runtime is missing (for example ``node_missing``).
    # Only status, sign-in, settings, the vault and repair then run. It can only
    # restrict a boot; empty boots the full composition.
    seraph_management_only: str = ""
    # Built cockpit (``frontend/dist``) the backend serves at ``/`` when set;
    # the native host launcher sets it. Empty serves no frontend.
    seraph_frontend_dist: str = ""

    # Phase 1 — Soul & Memory
    soul_file: str = "soul.md"
    embedding_model: str = ""
    memory_search_top_k: int = 5
    context_window_token_budget: int = 12000  # max tokens for conversation history
    context_window_keep_first: int = 2        # always keep first N messages
    context_window_keep_recent: int = 20      # always keep last N messages

    # Phase 2 — Capable Executor
    sandbox_url: str = "http://sandbox:8060"
    sandbox_timeout: int = 35
    repo_sandbox: RepoSandboxSettings = Field(default_factory=RepoSandboxSettings)
    browser_timeout: int = 30
    browser_site_allowlist: str = ""  # comma-separated hostname patterns allowed for browse/search
    # Reviewed Node 22.12+/24 for the Cordis host (goal research); empty uses `node` on PATH.
    cordis_node_path: str = ""
    # ADR-026 D3 (#1622): default native Python + Rust plugin composition host;
    # set SERAPH_RUNTIME_COMPOSITION_MODE=cordis_legacy for the deprecated Node host.
    runtime_composition_mode: RuntimeCompositionMode = Field(
        default=RuntimeCompositionMode.NATIVE,
        validation_alias=AliasChoices(
            "SERAPH_RUNTIME_COMPOSITION_MODE",
            "RUNTIME_COMPOSITION_MODE",
            "seraph_runtime_composition_mode",
            "runtime_composition_mode",
        ),
    )

    @field_validator("runtime_composition_mode", mode="before")
    @classmethod
    def _normalize_runtime_composition_mode(cls, value: object) -> object:
        if value is None:
            return RuntimeCompositionMode.NATIVE
        if isinstance(value, RuntimeCompositionMode):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if not normalized:
                return RuntimeCompositionMode.NATIVE
            return normalized
        return value
    # ADR-036 §6 named composition profile (#1204): local, prod or headless.
    # Empty derives it from DEPLOYMENT_ENVIRONMENT (production -> prod, else local).
    composition_profile: str = ""
    browser_site_blocklist: str = ""  # comma-separated hostname patterns blocked for browse/search

    # Phase 3.5 — Timeouts
    agent_chat_timeout: int = 120    # seconds
    guardian_state_timeout_seconds: int = 5
    agent_strategist_timeout: int = 60  # seconds
    agent_briefing_timeout: int = 60  # daily briefing + evening review LiteLLM calls
    consolidation_llm_timeout: int = 30  # memory consolidation LiteLLM call
    web_search_timeout: int = 15  # DDGS web search per-call

    # Phase 4 — Recursive Delegation
    # USE_DELEGATION is retired (#1338): the seraph.delegation.v1#enabled patch
    # row selects the orchestrator and specialists. The field stays only so boot
    # can see a stale value and ignore (default) or refuse (non-default) it.
    use_delegation: bool = False
    delegation_max_depth: int = 1            # 1 = orchestrator → specialists
    orchestrator_max_steps: int = 8          # max delegation steps for orchestrator

    # Phase 3 — Scheduler & Proactivity
    # SCHEDULER_ENABLED is retired (#1337): the seraph.scheduler.v1#enabled
    # patch row selects the scheduler. The field stays only so boot can see a
    # stale value and ignore (default) or refuse (non-default) it; nothing
    # else reads it.
    scheduler_enabled: bool = True
    # ADR-035 amendment #1178: background, informational re-read of NEAR's
    # public catalog for enabled NEAR TEE slots (never blocks dispatch).
    near_tee_catalog_refresh_enabled: bool = True
    # ADR-042 (#1472): explicit opt-in NEAR TEE cryptographic attestation and
    # operator-pinned offline trust-anchor paths (zero OS trust-store fallback,
    # zero network fetch, zero ambient credentials).
    near_attestation_enabled: bool = False
    near_attestation_intel_root_ca_path: str | None = None
    near_attestation_tdx_collateral_path: str | None = None
    near_attestation_nras_jwks_path: str | None = None
    near_attestation_nras_issuer: str | None = None
    near_attestation_expected_mr_td: str | None = None
    near_attestation_expected_rtmrs_path: str | None = None
    proactivity_level: int = 3  # 1-5 scale
    morning_briefing_hour: int = 8
    research_dossier_daily_hour: int = Field(default=8, ge=0, le=23)
    evening_review_hour: int = 21
    memory_consolidation_interval_min: int = 30
    goal_check_interval_hours: int = 4
    calendar_scan_interval_min: int = 15
    strategist_interval_min: int = 15
    user_timezone: str = "UTC"
    working_hours_start: int = 9
    working_hours_end: int = 17
    observer_git_repo_path: str = ""
    deep_work_apps: str = ""  # comma-separated extra app keywords for deep work detection

    # Screen Activity Tracking
    activity_digest_hour: int = 20                    # 8 PM daily digest
    weekly_review_hour: int = 18                      # 6 PM Sunday weekly review
    screen_observation_retention_days: int = 90        # keep 90 days of observations
    screen_capture_archive_dir: str = ""
    screen_analysis_min_seconds_between_captures: int = 0
    screen_analysis_max_daily_captures: int = 0
    screen_capture_archive_retention_days: int = 365
    screen_capture_archive_max_mb: int = 0
    # Retired (#1339): the disable-only seraph.scheduler.v1#screenshot_folder_ingest
    # row; the field stays only so boot can see a stale value.
    screenshot_folder_ingest_enabled: bool = True
    screenshot_folder_ingest_interval_min: int = 1
    screenshot_folder_ingest_limit: int = 100
    screenshot_folder_analysis_interval_seconds: int = 1
    screenshot_folder_analysis_limit: int = 100
    screenshot_folder_analysis_concurrency: int = 2
    # Match the bounded OpenRouter vision request deadline.  A shorter job
    # timeout would cancel a queued/active remote request while its provider
    # outcome is still uncertain.
    screenshot_folder_analysis_job_timeout_seconds: int = 120
    # Retired (#1340): the disable-only seraph.scheduler.v1#screenshot_observation_digest
    # row; the field stays only so boot can see a stale value.
    screenshot_observation_digest_enabled: bool = True
    screenshot_observation_digest_interval_min: int = 15
    screenshot_observation_digest_window_min: int = 30
    screenshot_observation_digest_max_chars: int = 6000
    screen_derived_llm_allow_remote: bool = False
    screen_derived_llm_require_profile_proof: bool = True
    screen_analysis_provider: str = ""  # openrouter enables governed semantic screenshot analysis
    screen_analysis_model: str = ""
    report_archive_dir: str = ""
    # Retired (#1341): the disable-only seraph.scheduler.v1#end_of_day_report
    # row; the field stays only so boot can see a stale value.
    end_of_day_report_enabled: bool = True
    end_of_day_report_hour: int = 21
    end_of_day_report_llm_enabled: bool = True
    email_reports_enabled: bool = False
    email_reports_preview_required: bool = True
    email_reports_to: str = ""
    email_reports_to_allowlist: str = ""
    email_reports_from: str = ""
    email_reports_reply_to: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    resend_api_key: str = ""
    resend_api_url: str = "https://api.resend.com/emails"
    resend_template_id: str = ""

    # Local CPU-only Voice Sidecar (Phase 1 #1624)
    voice_service_url: str = "http://127.0.0.1:7221"
    voice_default_tts_voice: str = "af_heart"

    # Native Rust MCP Host & Plugins Config (Phase 2 #1625)
    mcp_host_url: str = ""
    mcp_host_token: str = ""
    plugins_config_path: str = ""
    core_host_label: str = ""

    # Vault
    vault_encryption_key: str = ""  # Fernet key; auto-generates key file when empty

    # Optional Connector OAuth client identifiers and native opt-ins (#1675; IMAP/SMTP excluded)
    slack_oauth_client_id: str = ""
    slack_connector_enabled: bool = False
    slack_connector_writes_enabled: bool = False
    m365_oauth_client_id: str = ""
    m365_connector_enabled: bool = False
    m365_connector_writes_enabled: bool = False

    # Explicit operator-configured note vault root for bounded local note appends (ADR-044)
    note_vault_root: str = ""

    # LLM Call Logging
    llm_log_enabled: bool = True
    llm_log_content: bool = False          # include messages/response (large)
    llm_log_dir: str = "/app/logs"
    llm_log_max_bytes: int = 52_428_800    # 50 MB per file
    llm_log_backup_count: int = 5          # keep 5 rotated files

    model_config = SettingsConfigDict(
        env_file=resolve_settings_env_file(),
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )


# ADR-040: the env-driven local model path is retired. These names are
# ignored (they create no route); a value left in the environment or the
# dotenv file is reported by name at startup, never by value.
RETIRED_LOCAL_MODEL_ENV_NAMES: tuple[str, ...] = (
    "LOCAL_MODEL",
    "LOCAL_LLM_API_KEY",
    "LOCAL_LLM_API_BASE",
    "LOCAL_RUNTIME_PATHS",
    "LOCAL_RUNTIME_CONTEXT_WINDOW_TOKENS",
    "LOCAL_RUNTIME_PROMPT_SAFETY_RATIO",
    "LOCAL_RUNTIME_TOOL_RESERVE_TOKENS",
    "LOCAL_RUNTIME_MIN_SECTION_TOKENS",
    "SERAPH_VLM_MODE",
    "SERAPH_VLM_BASE_URL",
    "SERAPH_VLM_BACKEND_URL",
    "SERAPH_VLM_API_KEY",
    "SERAPH_VLM_FEEDER_WINDOW",
    "LOCAL_VLM_BASE_URL",
    "LOCAL_VLM_MODEL",
    "LOCAL_VLM_API_KEY",
    "LOCAL_VLM_TIMEOUT_SECONDS",
)


settings = Settings()
