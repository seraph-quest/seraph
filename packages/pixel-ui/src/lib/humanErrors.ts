import { CommunicationTonePreset } from "../types";

export enum HumanErrorKind {
  Auth = "auth",
  Forbidden = "forbidden",
  NotFound = "not_found",
  Conflict = "conflict",
  ManagementOnly = "management_only",
  ModelUnavailable = "model_unavailable",
  ConsentRequired = "consent_required",
  BackendUnavailable = "backend_unavailable",
  Timeout = "timeout",
  Offline = "offline",
  Microphone = "microphone",
  Speech = "speech",
  VoiceSocket = "voice_socket",
  Unknown = "unknown",
}

export enum HumanErrorAction {
  SignIn = "sign_in",
  OpenSettings = "open_settings",
  OpenArmory = "open_armory",
  Retry = "retry",
  Reload = "reload",
  None = "none",
}

export interface HumanizedError {
  kind: HumanErrorKind;
  title: string;
  summary: string;
  action: HumanErrorAction;
  actionLabel: string | null;
  raw: string;
  retryable: boolean;
}

export interface TonePresetOption {
  preset: CommunicationTonePreset;
  label: string;
  summary: string;
  preview: string;
}

export const COMMUNICATION_TONE_OPTIONS: ReadonlyArray<TonePresetOption> = [
  {
    preset: CommunicationTonePreset.CalmDirect,
    label: "Calm & Direct",
    summary: "Concise, grounded answers with trade-offs stated plainly.",
    preview:
      "Two priorities stand out today: finish your core draft and protect a quiet afternoon block. Want me to put that on your plan?",
  },
  {
    preset: CommunicationTonePreset.WarmCoach,
    label: "Warm Coach",
    summary: "Encouraging, steady, and practical step-by-step support.",
    preview:
      "Good morning — you've got strong momentum. Let's pick one clear win for this morning and keep the rest light and doable.",
  },
  {
    preset: CommunicationTonePreset.LightRpgCompanion,
    label: "Light RPG Companion",
    summary: "Concrete guidance with occasional upbeat quest-companion warmth.",
    preview:
      "Ready when you are. Your top quest today is finishing the draft before noon — want to review the next checkpoint together?",
  },
];

const TOOL_LABELS: Readonly<Record<string, string>> = {
  get_goals: "Read goals",
  create_goal: "Create goal",
  update_goal: "Update goal",
  view_soul: "Read profile notes",
  update_soul: "Update profile notes",
  memory_recall: "Search memory",
  memory_search: "Search memory",
  shell_execute: "Run command",
  execute_code: "Run script",
  browse_webpage: "Read webpage",
  web_search: "Search the web",
  "http-request": "Fetch webpage",
  "connector.send": "Send external message",
  "browser.forgejo-forms.v1": "Submit form in browser",
  read_file: "Read file",
  write_file: "Write file",
  list_files: "List files",
  send_notification: "Send notification",
};

export const ROUTE_BLOCK_REASON_LABELS: Readonly<Record<string, string>> = {
  near_tee_credential_required: "Add your NEAR AI API key in Settings → Model.",
  near_tee_embedding_evidence_required: "NEAR embeddings require reviewed source evidence before dispatch; lexical fallback stays active.",
  near_tee_purpose_consent_required: "Confirm NEAR plaintext egress consent for this slot in Settings → Model.",
  near_tee_route_unsupported: "This route is not supported on the NEAR AI TEE allowlist.",
  near_tee_slot_disabled: "This NEAR AI model slot is disabled. Enable it in Settings → Model.",
  near_tee_slot_unconfigured: "This NEAR AI model slot is not configured yet. Choose a model in Settings → Model.",
  no_active_provider: "No active AI provider is enabled. Configure one in Settings → Model.",
  no_governed_route: "No compliant model route is available for this task. Check Settings → Model.",
  openrouter_retired: "OpenRouter is retired by policy. Select NEAR AI or Your Own Server in Settings → Model.",
  provider_policy_revoked: "Sending data to model providers is switched off (revoked). Allow it again for this slot in Settings → Model.",
};

const READINESS_REASON_LABELS: ReadonlyArray<[RegExp, string]> = [
  [/\b401\b|unauth|authentication_required|sign[\s-]in/i, "Sign in is required before checking model readiness."],
  [/\b403\b|forbidden|operator_console_required/i, "This action is blocked by access rules on the server."],
  [/management_only/i, "This server is paused in management-only mode right now."],
  [/openrouter/i, "OpenRouter is disabled by policy. Select an approved model route in Settings."],
  [/\bconsent\b|permission|policy/i, "Permission or consent is needed before using this model."],
  [/no model|not configured|configuration_required|missing.*model|profile_missing/i, "No AI model is set up yet. Open Model Settings to choose one."],
  [/unreachable|connection refused|\boffline\b|network/i, "The AI model server could not be reached right now."],
  [/\btimeout\b|timed out/i, "The AI model check timed out. Try again in a moment."],
];

export function humanizeToolName(toolName: string): string {
  const trimmed = toolName.trim();
  if (!trimmed) {
    return "Run helper";
  }
  const exact = TOOL_LABELS[trimmed];
  if (exact) {
    return exact;
  }
  const cleaned = trimmed
    .replace(/[._-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) {
    return "Run helper";
  }
  return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
}

const PROVIDER_POLICY_LABELS: Readonly<Record<string, string>> = {
  own_server_only: "My Own Server",
  near_ai_only: "Private Cloud (NEAR AI)",
  near_tee_only: "Private Cloud (NEAR AI)",
  disabled: "Not configured",
};

const MODEL_PROFILE_LABELS: Readonly<Record<string, string>> = {
  "own_server.text": "Local / Tailscale text route",
  "own_server.vision": "Local / Tailscale vision route",
  "near_ai.text": "Private Cloud text route",
  "near_ai.vision": "Private Cloud vision route",
  "near_tee.text": "Private Cloud text route",
  "near_tee.vision": "Private Cloud vision route",
};

export function humanizeProviderPolicy(policy: string | null | undefined): string {
  const key = (policy ?? "").trim().toLowerCase();
  if (!key) return "Not configured";
  const exact = PROVIDER_POLICY_LABELS[key];
  if (exact) return exact;
  return key.replace(/_/g, " ").replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function humanizeModelProfile(profile: string | null | undefined): string {
  const key = (profile ?? "").trim().toLowerCase();
  if (!key) return "Default route";
  const exact = MODEL_PROFILE_LABELS[key];
  if (exact) return exact;
  return key.replace(/[._-]+/g, " ").replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function humanizeReadinessReason(reason: string): string {
  const trimmed = reason.trim();
  if (!trimmed) {
    return "The AI model is not ready yet.";
  }
  const exact = ROUTE_BLOCK_REASON_LABELS[trimmed];
  if (exact) {
    return exact;
  }
  for (const [pattern, label] of READINESS_REASON_LABELS) {
    if (pattern.test(trimmed)) {
      return label;
    }
  }
  return trimmed;
}

export function humanizeError(raw: string, statusCode?: number): HumanizedError {
  const text = raw.trim();

  if (
    statusCode === 401
    || /\b401\b|unauthorized|authentication_required|pairing expired|sign[\s-]in required|invalid.*password/i.test(text)
  ) {
    const expired = /pairing expired/i.test(text);
    return {
      kind: HumanErrorKind.Auth,
      title: expired ? "Device Pairing Expired" : "Sign-In Required",
      summary: expired
        ? "Re-pair this device from your Seraph computer to reconnect."
        : "Sign in with your password to continue.",
      action: HumanErrorAction.SignIn,
      actionLabel: expired ? "Open Setup" : "Sign In",
      raw: text,
      retryable: false,
    };
  }

  if (statusCode === 403 || /\b403\b|forbidden|operator_console_required/i.test(text)) {
    return {
      kind: HumanErrorKind.Forbidden,
      title: "Access Blocked",
      summary: "This action isn't allowed for the current session or device.",
      action: HumanErrorAction.OpenArmory,
      actionLabel: "Open Setup & Add-ons",
      raw: text,
      retryable: false,
    };
  }

  if (/ownership_proof_required|ownership_required|continuity cookie|other_identity_active/i.test(text)) {
    return {
      kind: HumanErrorKind.Forbidden,
      title: "Original Browser or Recovery Code Needed",
      summary: "Sign in from the browser you used to set up Seraph, or use your recovery code to manage this item.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Open Security Settings",
      raw: text,
      retryable: false,
    };
  }

  if (/owner_identity_revoked|ownership_identity_revoked/i.test(text)) {
    return {
      kind: HumanErrorKind.Auth,
      title: "Account Link Was Removed",
      summary: "The account link used for this connection was removed. Reconnect it from your current sign-in.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Open Security Settings",
      raw: text,
      retryable: false,
    };
  }

  if (/legacy_rebind_required|legacy_ownership_unproved/i.test(text)) {
    return {
      kind: HumanErrorKind.Forbidden,
      title: "Previous Work Stays Locked",
      summary: "Older records couldn't be matched to this sign-in automatically. Start fresh work here or use your recovery code.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Open Security Settings",
      raw: text,
      retryable: false,
    };
  }

  if (/recovery_preview_stale/i.test(text)) {
    return {
      kind: HumanErrorKind.Conflict,
      title: "List Changed — Refresh Preview",
      summary: "One or more selected items changed before you confirmed. Refresh the preview and try again.",
      action: HumanErrorAction.Reload,
      actionLabel: "Refresh",
      raw: text,
      retryable: true,
    };
  }

  if (/historical_effect_reconciliation_required/i.test(text)) {
    return {
      kind: HumanErrorKind.Conflict,
      title: "Needs Review Before Continuing",
      summary: "Earlier actions couldn't be confirmed automatically, so Seraph won't replay them.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Review Details",
      raw: text,
      retryable: false,
    };
  }

  if (/ownership_storage_unavailable/i.test(text)) {
    return {
      kind: HumanErrorKind.BackendUnavailable,
      title: "Account Recovery Temporarily Unavailable",
      summary: "Seraph couldn't read your saved account recovery details right now. Try again shortly.",
      action: HumanErrorAction.Retry,
      actionLabel: "Try Again",
      raw: text,
      retryable: true,
    };
  }

  if (/composition_not_quiescent/i.test(text)) {
    return {
      kind: HumanErrorKind.Conflict,
      title: "Wait for Active Tasks to Finish",
      summary: "Seraph is still finishing an active task. Wait a moment and try again.",
      action: HumanErrorAction.Retry,
      actionLabel: "Try Again",
      raw: text,
      retryable: true,
    };
  }

  if (/management_only/i.test(text)) {
    return {
      kind: HumanErrorKind.ManagementOnly,
      title: "Server in Safe Mode",
      summary: "Your server is running in management-only mode, so chat and tools are paused.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Open Settings",
      raw: text,
      retryable: false,
    };
  }

  if (
    /cordis_host_unavailable|cordis_runtime_build_stale|runtime_build_stale|runtime_package_invalid_or_missing|node_unsupported|node_missing|composition_dependency_missing|composition_inventory_invalid|composition_boot_proof_missing|delegation_owner_not_ready|lifecycle_status_unreadable|readiness_not_checked|owner epoch|owner_epoch/i.test(text)
  ) {
    return {
      kind: HumanErrorKind.BackendUnavailable,
      title: "Background Service Needs Attention",
      summary: "One of Seraph's internal background services isn't ready yet. Check Advanced diagnostics in Settings.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Open Settings",
      raw: text,
      retryable: true,
    };
  }

  if (/session_low_risk/i.test(text)) {
    return {
      kind: HumanErrorKind.ConsentRequired,
      title: "Local Draft Permission Only",
      summary: "This quick permission only allows unsent local drafts and small local note appends. Sending or changing outside services still asks you first.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Review Permissions",
      raw: text,
      retryable: false,
    };
  }

  if (/exact[_-]digest/i.test(text)) {
    return {
      kind: HumanErrorKind.ConsentRequired,
      title: "Your Approval Is Required",
      summary: "Seraph won't make this change until you review the exact details and approve it.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Review Approvals",
      raw: text,
      retryable: false,
    };
  }

  if (/forgejo_owner_vault_credential_required|forgejo_vault_credential_schema_invalid/i.test(text)) {
    return {
      kind: HumanErrorKind.Auth,
      title: "Forgejo Login Details Needed",
      summary: "Enter your Forgejo username and password or access token to connect.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Open Connections",
      raw: text,
      retryable: false,
    };
  }

  if (/forgejo_original_authenticated_root_inactive/i.test(text)) {
    return {
      kind: HumanErrorKind.Auth,
      title: "Please Sign In Again",
      summary: "Your sign-in session is no longer active. Sign in again to manage Forgejo.",
      action: HumanErrorAction.SignIn,
      actionLabel: "Sign In",
      raw: text,
      retryable: false,
    };
  }

  if (/mcp_endpoint_refused/i.test(text)) {
    return {
      kind: HumanErrorKind.Forbidden,
      title: "Server Address Not Allowed",
      summary: "That server URL didn't pass Seraph's safety checks. Use an HTTPS URL or an approved local address.",
      action: HumanErrorAction.None,
      actionLabel: null,
      raw: text,
      retryable: false,
    };
  }

  if (/mcp_server_packaged|mcp_server_managed_by_plugins_yaml/i.test(text)) {
    return {
      kind: HumanErrorKind.Forbidden,
      title: "Managed by Installed Pack",
      summary: "This tool server is managed by an installed pack or config file, so edit it there instead.",
      action: HumanErrorAction.None,
      actionLabel: null,
      raw: text,
      retryable: false,
    };
  }

  if (/openrouter/i.test(text)) {
    return {
      kind: HumanErrorKind.ModelUnavailable,
      title: "AI Model Needs Setup",
      summary: "OpenRouter is disabled by policy. Choose an approved model route in Settings.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Open Model Settings",
      raw: text,
      retryable: false,
    };
  }

  if (/\bconsent\b|policy block|blocked by policy/i.test(text)) {
    return {
      kind: HumanErrorKind.ConsentRequired,
      title: "Approval or Consent Needed",
      summary: "Seraph paused this request until you review permissions or consent in Settings.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Review Permissions",
      raw: text,
      retryable: false,
    };
  }

  if (/model slot|provider profile|inference_readiness|no model configured/i.test(text)) {
    return {
      kind: HumanErrorKind.ModelUnavailable,
      title: "AI Model Needs Setup",
      summary: "Your AI model isn't ready yet. Check your model configuration in Settings.",
      action: HumanErrorAction.OpenSettings,
      actionLabel: "Open Model Settings",
      raw: text,
      retryable: false,
    };
  }

  if (/browser_profile_revoked/i.test(text)) {
    return {
      kind: HumanErrorKind.Forbidden,
      title: "Browser Profile Revoked",
      summary: "This dedicated browser profile was revoked and cannot be reused.",
      action: HumanErrorAction.None,
      actionLabel: null,
      raw: text,
      retryable: false,
    };
  }

  if (/browser_profile_kill_switch_active/i.test(text)) {
    return {
      kind: HumanErrorKind.Forbidden,
      title: "Browser Kill Switch Active",
      summary: "The dedicated browser kill switch is active. Reset it before opening a new session.",
      action: HumanErrorAction.None,
      actionLabel: null,
      raw: text,
      retryable: false,
    };
  }

  if (/browser_profile_session_active/i.test(text)) {
    return {
      kind: HumanErrorKind.Conflict,
      title: "Browser Session Active",
      summary: "A dedicated browser session is currently open. Close it before changing settings.",
      action: HumanErrorAction.None,
      actionLabel: null,
      raw: text,
      retryable: false,
    };
  }

  if (/browser_profile_session_unclosed/i.test(text)) {
    return {
      kind: HumanErrorKind.Conflict,
      title: "Previous Session Unclosed",
      summary: "The previous dedicated browser session failed to close cleanly. Close it before continuing.",
      action: HumanErrorAction.None,
      actionLabel: null,
      raw: text,
      retryable: false,
    };
  }

  if (statusCode === 409 || /\b409\b|revision conflict|changed elsewhere/i.test(text)) {
    return {
      kind: HumanErrorKind.Conflict,
      title: "Updated Elsewhere",
      summary: "This item changed since you opened it. Reload to get the latest version and try again.",
      action: HumanErrorAction.Reload,
      actionLabel: "Reload",
      raw: text,
      retryable: true,
    };
  }

  if (statusCode === 504 || /\b504\b|gateway timeout|timed out|\btimeout\b/i.test(text)) {
    return {
      kind: HumanErrorKind.Timeout,
      title: "Request Timed Out",
      summary: "Your server took too long to answer. Try again in a moment.",
      action: HumanErrorAction.Retry,
      actionLabel: "Try Again",
      raw: text,
      retryable: false,
    };
  }

  if (
    statusCode === 502
    || statusCode === 503
    || /\b502\b|\b503\b|bad gateway|service unavailable/i.test(text)
  ) {
    return {
      kind: HumanErrorKind.BackendUnavailable,
      title: "Server Temporarily Unavailable",
      summary: "Your Seraph server is starting up or unreachable right now.",
      action: HumanErrorAction.OpenArmory,
      actionLabel: "Check Connection",
      raw: text,
      retryable: false,
    };
  }

  if (/connection refused|unreachable|\boffline\b|network error|failed to fetch/i.test(text)) {
    return {
      kind: HumanErrorKind.Offline,
      title: "Can't Reach Seraph",
      summary: "Check that your Seraph server is running and this device is connected.",
      action: HumanErrorAction.OpenArmory,
      actionLabel: "Check Connection",
      raw: text,
      retryable: false,
    };
  }

  if (/voice socket failed|voice connection lost/i.test(text)) {
    return {
      kind: HumanErrorKind.VoiceSocket,
      title: "Voice Connection Lost",
      summary: "Could not keep the live voice link open. Check your connection or try again.",
      action: HumanErrorAction.OpenArmory,
      actionLabel: "Check Connection",
      raw: text,
      retryable: false,
    };
  }

  if (/microphone|\bmic\b|audio capture/i.test(text)) {
    return {
      kind: HumanErrorKind.Microphone,
      title: "Microphone Unavailable",
      summary: "Check that microphone access is enabled for Seraph in system settings.",
      action: HumanErrorAction.Retry,
      actionLabel: "Try Again",
      raw: text,
      retryable: true,
    };
  }

  if (/\bspeech\b|\brecognition\b|\bstt\b/i.test(text)) {
    return {
      kind: HumanErrorKind.Speech,
      title: "Speech Recognition Issue",
      summary: "Could not listen right now. Check Speech permission or try speaking again.",
      action: HumanErrorAction.Retry,
      actionLabel: "Try Again",
      raw: text,
      retryable: true,
    };
  }

  if (statusCode === 404 || /\b404\b|not found/i.test(text)) {
    return {
      kind: HumanErrorKind.NotFound,
      title: "Not Found",
      summary: "The requested item or endpoint wasn't found on your server.",
      action: HumanErrorAction.Retry,
      actionLabel: "Refresh",
      raw: text,
      retryable: true,
    };
  }

  return {
    kind: HumanErrorKind.Unknown,
    title: "Something Went Wrong",
    summary: text || "An unexpected error occurred. Try again or check Details.",
    action: HumanErrorAction.Retry,
    actionLabel: "Try Again",
    raw: text,
    retryable: true,
  };
}
