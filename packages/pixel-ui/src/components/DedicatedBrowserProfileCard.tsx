import { useCallback, useEffect, useRef, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  DedicatedBrowserProfileState,
  FrameVariant,
  MeshNodeStatus,
  NodeCapabilityState,
  type BrowserEdgeRelayStatus,
  type DedicatedBrowserProfileSummary,
} from "../types";
import { humanizeError } from "../lib/humanErrors";
import { PixelBadge, PixelButton, PixelFrame } from "./primitives";

export enum HandoffReason {
  TwoFactorAuth = "two_factor_auth",
  CaptchaChallenge = "captcha_challenge",
  InteractiveLogin = "interactive_login",
}

export enum HandoffStatus {
  PendingOperator = "pending_operator",
  Resumed = "resumed",
  Cancelled = "cancelled",
  Expired = "expired",
}

export enum HandoffResolution {
  Cleared = "cleared",
  Cancelled = "cancelled",
}

export interface BrowserPhoneHandoffSummary {
  handoff_id: string;
  profile_slug: string;
  origin: string;
  reason: HandoffReason;
  status: HandoffStatus;
  challenge_digest: string;
  phone_node_id: string;
  phone_label: string;
  created_at: string;
  expires_at: string;
  resolved_at?: string | null;
  resolution?: HandoffResolution | null;
  auto_solve_attempted?: boolean;
}

function isHandoffReason(value: unknown): value is HandoffReason {
  return (
    value === HandoffReason.TwoFactorAuth
    || value === HandoffReason.CaptchaChallenge
    || value === HandoffReason.InteractiveLogin
  );
}

function isHandoffStatus(value: unknown): value is HandoffStatus {
  return (
    value === HandoffStatus.PendingOperator
    || value === HandoffStatus.Resumed
    || value === HandoffStatus.Cancelled
    || value === HandoffStatus.Expired
  );
}

function isValidHandoff(raw: unknown): raw is BrowserPhoneHandoffSummary {
  if (!raw || typeof raw !== "object") return false;
  const h = raw as Partial<BrowserPhoneHandoffSummary>;
  return (
    typeof h.handoff_id === "string"
    && typeof h.profile_slug === "string"
    && typeof h.origin === "string"
    && isHandoffReason(h.reason)
    && isHandoffStatus(h.status)
    && typeof h.challenge_digest === "string"
    && typeof h.phone_node_id === "string"
    && typeof h.phone_label === "string"
    && typeof h.created_at === "string"
    && typeof h.expires_at === "string"
  );
}

function handoffBannerText(reason: HandoffReason): string {
  switch (reason) {
    case HandoffReason.TwoFactorAuth:
      return "Paused for 2FA on paired phone";
    case HandoffReason.CaptchaChallenge:
      return "Paused for CAPTCHA on paired phone";
    case HandoffReason.InteractiveLogin:
      return "Paused for sign-in on paired phone";
  }
}

export interface DedicatedBrowserProfileCardProps {
  bridge: SeraphHostBridge;
  mobileLocked: boolean | null;
}

function profileStateTone(state: DedicatedBrowserProfileState, killSwitchActive: boolean): BadgeTone {
  if (killSwitchActive || state === DedicatedBrowserProfileState.Revoked) {
    return BadgeTone.Blocked;
  }
  switch (state) {
    case DedicatedBrowserProfileState.Active:
      return BadgeTone.Working;
    case DedicatedBrowserProfileState.Ready:
      return BadgeTone.Ready;
    default:
      return BadgeTone.Off;
  }
}

async function readErrorText(resp: Response, fallback: string): Promise<string> {
  try {
    const payload = (await resp.json()) as { detail?: unknown };
    if (typeof payload.detail === "string" && payload.detail.trim()) {
      return humanizeError(payload.detail, resp.status).summary;
    }
    if (payload.detail && typeof payload.detail === "object") {
      const code = (payload.detail as { code?: unknown }).code;
      if (typeof code === "string" && code.trim()) {
        return humanizeError(code, resp.status).summary;
      }
    }
  } catch {
    // Non-JSON error body; fall through.
  }
  return `${fallback} (HTTP ${resp.status}).`;
}

function isMeshNodeStatus(value: unknown): value is MeshNodeStatus {
  return (
    value === MeshNodeStatus.Online
    || value === MeshNodeStatus.Stale
    || value === MeshNodeStatus.Offline
    || value === MeshNodeStatus.Revoked
    || value === MeshNodeStatus.Unpaired
  );
}

function isNodeCapabilityState(value: unknown): value is NodeCapabilityState {
  return (
    value === NodeCapabilityState.Ready
    || value === NodeCapabilityState.NeedsAuth
    || value === NodeCapabilityState.NeedsSetup
    || value === NodeCapabilityState.Offline
    || value === NodeCapabilityState.Blocked
    || value === NodeCapabilityState.Disabled
  );
}

function isValidEdgeRelayNode(raw: unknown): boolean {
  if (!raw || typeof raw !== "object") return false;
  const node = raw as Record<string, unknown>;
  return (
    typeof node.node_id === "string"
    && typeof node.label === "string"
    && isMeshNodeStatus(node.status)
    && typeof node.platform === "string"
    && typeof node.paired === "boolean"
    && typeof node.revoked === "boolean"
    && typeof node.can_dispatch === "boolean"
    && isNodeCapabilityState(node.browser_capability_state)
    && Array.isArray(node.mcp_servers)
    && node.mcp_servers.every((item) => typeof item === "string")
    && typeof node.has_dsh_browser_agent === "boolean"
  );
}

function isValidEdgeRelayStatus(raw: unknown): raw is BrowserEdgeRelayStatus {
  if (!raw || typeof raw !== "object") return false;
  const candidate = raw as Partial<BrowserEdgeRelayStatus>;
  return (
    typeof candidate.available === "boolean"
    && typeof candidate.server_name === "string"
    && Array.isArray(candidate.paired_browser_nodes)
    && candidate.paired_browser_nodes.every(isValidEdgeRelayNode)
    && typeof candidate.kill_switch_active === "boolean"
    && typeof candidate.profile_revoked === "boolean"
    && typeof candidate.profile_state === "string"
    && (candidate.blocked_reason === null || typeof candidate.blocked_reason === "string")
    && typeof candidate.site_policy_note === "string"
  );
}

function formatEdgeRelayBlockedReason(reason: string | null): string {
  switch (reason) {
    case "browser_profile_revoked":
      return "Profile revoked";
    case "browser_profile_kill_switch_active":
      return "Kill switch active";
    case "browser_profile_paused_for_handoff":
      return "Paused for handoff";
    case "no_paired_browser_edge_node":
      return "No paired browser node";
    case "browser_edge_node_offline":
      return "Edge node offline";
    case "browser_edge_node_capability_not_ready":
      return "Browser capability not ready";
    case null:
      return "Unavailable";
    default:
      return reason.replace(/_/g, " ");
  }
}

function edgeRelayNodeTone(status: MeshNodeStatus, capState: NodeCapabilityState): BadgeTone {
  if (status === MeshNodeStatus.Online && capState === NodeCapabilityState.Ready) {
    return BadgeTone.Ready;
  }
  if (status === MeshNodeStatus.Revoked || capState === NodeCapabilityState.Blocked) {
    return BadgeTone.Blocked;
  }
  return BadgeTone.NeedsYou;
}

export function DedicatedBrowserProfileCard({
  bridge,
  mobileLocked,
}: DedicatedBrowserProfileCardProps) {
  const [profile, setProfile] = useState<DedicatedBrowserProfileSummary | null>(null);
  const [edgeRelay, setEdgeRelay] = useState<BrowserEdgeRelayStatus | null>(null);
  const [edgeRelayError, setEdgeRelayError] = useState<string | null>(null);
  const [handoffs, setHandoffs] = useState<BrowserPhoneHandoffSummary[]>([]);
  const [slugDraft, setSlugDraft] = useState("everyday");
  const [originsDraft, setOriginsDraft] = useState("");
  const [acknowledged, setAcknowledged] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
    };
  }, []);

  const fetchActiveHandoffs = useCallback(async (isCurrent: () => boolean) => {
    try {
      const resp = await bridge.apiFetch("/api/browser/dedicated-profile/handoffs", {
        cache: "no-store",
      });
      if (!isCurrent()) return;
      if (!resp.ok) {
        // Preserve last-known handoffs while surfacing the load failure cleanly.
        setError(await readErrorText(resp, "Could not load paired-phone handoffs"));
        return;
      }
      const data = (await resp.json()) as { handoffs?: unknown };
      if (!isCurrent()) return;
      if (data?.handoffs === undefined) {
        setHandoffs([]);
        return;
      }
      if (Array.isArray(data.handoffs) && data.handoffs.every(isValidHandoff)) {
        setHandoffs(
          data.handoffs.filter((h) => h.status === HandoffStatus.PendingOperator),
        );
      } else {
        setError("Received malformed paired-phone handoff metadata.");
      }
    } catch {
      if (isCurrent()) {
        setError("Could not load paired-phone handoffs due to a network error.");
      }
    }
  }, [bridge]);

  const fetchEdgeRelayStatus = useCallback(async (isCurrent: () => boolean) => {
    try {
      const resp = await bridge.apiFetch("/api/browser/edge-relay", {
        cache: "no-store",
      });
      if (!isCurrent()) return;
      if (!resp.ok) {
        setEdgeRelay(null);
        setEdgeRelayError(await readErrorText(resp, "Could not load Mac Edge Relay status"));
        return;
      }
      const data = (await resp.json()) as unknown;
      if (!isCurrent()) return;
      if (isValidEdgeRelayStatus(data)) {
        setEdgeRelay(data);
        setEdgeRelayError(null);
      } else {
        setEdgeRelay(null);
        setEdgeRelayError("Mac Edge Relay status unavailable.");
      }
    } catch {
      if (isCurrent()) {
        setEdgeRelay(null);
        setEdgeRelayError("Could not load Mac Edge Relay status due to a network error.");
      }
    }
  }, [bridge]);

  const loadProfile = useCallback(async (preserveError = false) => {
    if (mobileLocked !== false) return;
    const seq = ++loadSeqRef.current;
    const isCurrent = () => mountedRef.current && loadSeqRef.current === seq;
    if (!preserveError) setError(null);
    try {
      const resp = await bridge.apiFetch("/api/browser/dedicated-profile", { cache: "no-store" });
      if (!isCurrent()) return;
      if (!resp.ok) {
        setError(await readErrorText(resp, "Could not load dedicated browser profile"));
        return;
      }
      const data = (await resp.json()) as DedicatedBrowserProfileSummary;
      if (!isCurrent()) return;
      setProfile(data);
      if (data.profile_slug) setSlugDraft(data.profile_slug);
      if (Array.isArray(data.allowed_origins)) {
        setOriginsDraft(data.allowed_origins.join(", "));
      }
      const tasks: Array<Promise<void>> = [fetchEdgeRelayStatus(isCurrent)];
      if (data.configured && data.state !== DedicatedBrowserProfileState.Revoked) {
        tasks.push(fetchActiveHandoffs(isCurrent));
      } else {
        setHandoffs([]);
      }
      await Promise.all(tasks);
    } catch {
      if (isCurrent()) setError("Could not load dedicated browser profile.");
    }
  }, [bridge, fetchActiveHandoffs, fetchEdgeRelayStatus, mobileLocked]);

  useEffect(() => {
    if (mobileLocked === false) {
      void loadProfile();
    }
  }, [mobileLocked, loadProfile]);

  const mutate = async (
    actionKey: string,
    path: string,
    body: Record<string, unknown>,
    successMsg: string,
  ) => {
    loadSeqRef.current += 1;
    setBusyAction(actionKey);
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setError(await readErrorText(resp, `Action '${actionKey}' failed`));
        if (resp.status === 409) {
          await loadProfile(true);
        }
        return;
      }
      const data = (await resp.json()) as DedicatedBrowserProfileSummary;
      if (!mountedRef.current) return;
      setProfile(data);
      if (actionKey === "kill-switch" || actionKey === "revoke") {
        setHandoffs([]);
      }
      if (data.profile_slug) setSlugDraft(data.profile_slug);
      if (Array.isArray(data.allowed_origins)) {
        setOriginsDraft(data.allowed_origins.join(", "));
      }
      setNotice(successMsg);
      if (actionKey === "kill-switch" || actionKey === "reset-kill-switch" || actionKey === "revoke") {
        const refreshSeq = ++loadSeqRef.current;
        await fetchEdgeRelayStatus(() => mountedRef.current && loadSeqRef.current === refreshSeq);
      }
    } catch {
      if (mountedRef.current) setError(`Action '${actionKey}' failed due to a network error.`);
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  };

  const resolveHandoff = async (
    handoff: BrowserPhoneHandoffSummary,
    resolution: HandoffResolution,
  ) => {
    loadSeqRef.current += 1;
    setBusyAction(`handoff:${resolution}`);
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/browser/dedicated-profile/handoffs/${encodeURIComponent(handoff.handoff_id)}/resolve`,
        {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            resolution,
            expected_challenge_digest: handoff.challenge_digest,
          }),
        },
      );
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setError(await readErrorText(resp, "Could not resolve paired-phone handoff"));
        if (resp.status === 409) {
          await loadProfile(true);
        }
        return;
      }
      const data = (await resp.json()) as { profile?: DedicatedBrowserProfileSummary };
      if (!mountedRef.current) return;
      if (data?.profile && typeof data.profile === "object") {
        setProfile(data.profile);
      }
      setHandoffs((prev) => prev.filter((item) => item.handoff_id !== handoff.handoff_id));
      setNotice(
        resolution === HandoffResolution.Cleared
          ? "Phone handoff cleared and browser profile resumed."
          : "Phone handoff cancelled.",
      );
    } catch {
      if (mountedRef.current) {
        setError("Could not resolve paired-phone handoff due to a network error.");
      }
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  };

  if (mobileLocked !== false) {
    return null;
  }

  const state = profile?.state ?? DedicatedBrowserProfileState.Disabled;
  const isRevoked = state === DedicatedBrowserProfileState.Revoked;
  const isConfigured = Boolean(profile?.configured);
  const trimmedSlug = slugDraft.trim();

  const handleConfigure = () => {
    if (!trimmedSlug) {
      setError("Profile name is required.");
      return;
    }
    const allowed_origins = originsDraft
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const body: Record<string, unknown> = {
      profile_slug: trimmedSlug,
      allowed_origins,
      acknowledge_dedicated_only: acknowledged,
    };
    if (isConfigured && profile && profile.revision >= 1) {
      body.expected_revision = profile.revision;
    }
    void mutate(
      "configure",
      "/api/browser/dedicated-profile/configure",
      body,
      "Dedicated browser profile saved.",
    );
  };

  return (
    <PixelFrame variant={FrameVariant.Gold} className="px-editor-card" data-testid="dedicated-browser-profile-card">
      <div className="px-row-between">
        <span className="px-label">Dedicated Browser Profile</span>
        <div className="px-row-gap">
          <PixelBadge tone={BadgeTone.Ready}>Never imports main browser cookies</PixelBadge>
          <PixelBadge tone={profileStateTone(state, Boolean(profile?.kill_switch_active))}>
            {profile?.kill_switch_active && !isRevoked ? "Kill switch on" : state}
          </PixelBadge>
        </div>
      </div>

      {error ? (
        <div className="px-row-between" role="alert" data-testid="dedicated-browser-profile-error">
          <span className="px-muted">{error}</span>
          {!profile ? (
            <PixelButton
              variant={ButtonVariant.Secondary}
              disabled={busyAction !== null}
              onClick={() => void loadProfile()}
            >
              <span>Retry</span>
            </PixelButton>
          ) : null}
        </div>
      ) : null}
      {notice ? (
        <div className="px-muted" role="status">
          {notice}
        </div>
      ) : null}

      <div className="px-muted">
        Use a separate Seraph-owned browser profile instead of your main browser. Submits,
        purchases, posts, payments, and deletes always require exact approval.
      </div>

      {Array.isArray(profile?.exact_approval_required_actions) && profile.exact_approval_required_actions.length > 0 ? (
        <div
          className="px-row-gap"
          style={{ flexWrap: "wrap" }}
          data-testid="dedicated-browser-exact-approval-actions"
        >
          <span className="px-label">Exact approval required:</span>
          {profile.exact_approval_required_actions.map((action) => (
            <PixelBadge key={action} tone={BadgeTone.NeedsYou}>
              {action}
            </PixelBadge>
          ))}
        </div>
      ) : null}

      {profile?.profile_dir ? (
        <div className="px-muted">Profile path: {profile.profile_dir}</div>
      ) : null}

      <PixelFrame
        variant={FrameVariant.Recessed}
        className="px-card"
        data-testid="dedicated-browser-edge-relay"
      >
        <div className="px-row-between">
          <span className="px-label">Mac Edge Relay (dsh-browser-agent)</span>
          <PixelBadge
            tone={
              edgeRelay?.available
                ? BadgeTone.Ready
                : edgeRelay?.profile_revoked || edgeRelay?.kill_switch_active
                  ? BadgeTone.Blocked
                  : BadgeTone.Off
            }
          >
            {edgeRelay ? (edgeRelay.available ? "Ready" : formatEdgeRelayBlockedReason(edgeRelay.blocked_reason)) : "Unavailable"}
          </PixelBadge>
        </div>
        {edgeRelayError ? (
          <div className="px-muted" role="alert" data-testid="dedicated-browser-edge-relay-error">
            {edgeRelayError}
          </div>
        ) : null}
        {edgeRelay ? (
          <>
            {edgeRelay.paired_browser_nodes.length === 0 ? (
              <div className="px-muted">
                No paired edge node currently reports the browser capability.
              </div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
                {edgeRelay.paired_browser_nodes.map((node) => (
                  <div key={node.node_id} className="px-row-between">
                    <span className="px-muted">
                      {node.label} ({node.node_id})
                    </span>
                    <div className="px-row-gap">
                      {node.has_dsh_browser_agent ? (
                        <PixelBadge tone={BadgeTone.Ready}>dsh-browser-agent</PixelBadge>
                      ) : null}
                      <PixelBadge tone={edgeRelayNodeTone(node.status, node.browser_capability_state)}>
                        {node.status} · {node.browser_capability_state}
                      </PixelBadge>
                    </div>
                  </div>
                ))}
              </div>
            )}
            <div className="px-muted">{edgeRelay.site_policy_note}</div>
          </>
        ) : null}
      </PixelFrame>

      {!isRevoked ? (
        <>
          <label className="px-form-row">
            <span className="px-label">Profile name</span>
            <input
              className="px-input"
              aria-label="Dedicated Profile Name"
              value={slugDraft}
              onChange={(e) => setSlugDraft(e.target.value)}
            />
          </label>
          <label className="px-form-row">
            <span className="px-label">Allowed HTTPS origins (comma-separated)</span>
            <input
              className="px-input"
              aria-label="Allowed HTTPS Origins"
              placeholder="https://example.com"
              value={originsDraft}
              onChange={(e) => setOriginsDraft(e.target.value)}
            />
          </label>
          <label className="px-row-gap">
            <input
              type="checkbox"
              checked={acknowledged}
              onChange={(e) => setAcknowledged(e.target.checked)}
            />
            <span className="px-muted">I will sign in manually to this dedicated profile only.</span>
          </label>
          <div className="px-row-gap">
            <PixelButton
              variant={ButtonVariant.Primary}
              disabled={!acknowledged || !trimmedSlug || busyAction !== null}
              onClick={handleConfigure}
            >
              <span>{isConfigured ? "Save Dedicated Profile" : "Enable Dedicated Profile"}</span>
            </PixelButton>
          </div>
        </>
      ) : null}

      {profile?.unclosed_session_id && !isRevoked ? (
        <div className="px-muted" role="alert" data-testid="dedicated-browser-profile-unclosed">
          The previous browser session ({profile.unclosed_session_id}) failed to close cleanly. Retry closing it before resetting the kill switch.
        </div>
      ) : null}

      {!isRevoked && handoffs.length > 0 ? (
        <div
          style={{ display: "flex", flexDirection: "column", gap: "8px" }}
          data-testid="dedicated-browser-profile-handoffs"
        >
          {handoffs.map((handoff) => (
            <PixelFrame
              key={handoff.handoff_id}
              variant={FrameVariant.Recessed}
              className="px-card"
              data-testid={`browser-handoff-${handoff.handoff_id}`}
            >
              <div className="px-row-between">
                <PixelBadge tone={BadgeTone.Working}>
                  {handoffBannerText(handoff.reason)}
                </PixelBadge>
                <span className="px-muted">{handoff.phone_label}</span>
              </div>
              <div className="px-muted">
                Origin: {handoff.origin} · Seraph paused automation and never solves or bypasses 2FA/CAPTCHA.
              </div>
              <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                <PixelButton
                  variant={ButtonVariant.Primary}
                  disabled={busyAction !== null}
                  onClick={() => void resolveHandoff(handoff, HandoffResolution.Cleared)}
                >
                  <span>Mark Cleared &amp; Resume</span>
                </PixelButton>
                <PixelButton
                  variant={ButtonVariant.Danger}
                  disabled={busyAction !== null}
                  onClick={() => void resolveHandoff(handoff, HandoffResolution.Cancelled)}
                >
                  <span>Cancel</span>
                </PixelButton>
              </div>
            </PixelFrame>
          ))}
        </div>
      ) : null}

      {isConfigured && profile ? (
        <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
          {!isRevoked
            && !profile.kill_switch_active
            && !profile.unclosed_session_id
            && !profile.paused_handoff_id
            && !profile.active_session_id ? (
            <PixelButton
              variant={ButtonVariant.Primary}
              disabled={busyAction !== null}
              onClick={() =>
                void mutate(
                  "open-session",
                  "/api/browser/dedicated-profile/session/open",
                  {},
                  "Dedicated browser session opened.",
                )
              }
            >
              <span>Open Session</span>
            </PixelButton>
          ) : null}
          {!isRevoked && profile.unclosed_session_id ? (
            <PixelButton
              variant={ButtonVariant.Secondary}
              disabled={busyAction !== null}
              onClick={() =>
                void mutate(
                  "kill-switch",
                  "/api/browser/dedicated-profile/kill-switch",
                  { expected_revision: profile.revision },
                  "Previous session closed and kill switch remains active.",
                )
              }
            >
              <span>Retry Close Session</span>
            </PixelButton>
          ) : null}
          {!isRevoked && !profile.kill_switch_active && !profile.unclosed_session_id ? (
            <PixelButton
              variant={ButtonVariant.Secondary}
              disabled={busyAction !== null}
              onClick={() =>
                void mutate(
                  "kill-switch",
                  "/api/browser/dedicated-profile/kill-switch",
                  { expected_revision: profile.revision },
                  "Kill switch enabled and active session closed.",
                )
              }
            >
              <span>Kill Switch (Close Session)</span>
            </PixelButton>
          ) : null}
          {!isRevoked && profile.kill_switch_active && !profile.unclosed_session_id ? (
            <PixelButton
              variant={ButtonVariant.Secondary}
              disabled={busyAction !== null}
              onClick={() =>
                void mutate(
                  "reset-kill-switch",
                  "/api/browser/dedicated-profile/reset-kill-switch",
                  { expected_revision: profile.revision },
                  "Kill switch cleared.",
                )
              }
            >
              <span>Reset Kill Switch</span>
            </PixelButton>
          ) : null}
          {!isRevoked ? (
            <PixelButton
              variant={ButtonVariant.Danger}
              disabled={busyAction !== null}
              onClick={() =>
                void mutate(
                  "revoke",
                  "/api/browser/dedicated-profile/revoke",
                  { expected_revision: profile.revision },
                  "Dedicated browser profile revoked.",
                )
              }
            >
              <span>Revoke Profile</span>
            </PixelButton>
          ) : null}
        </div>
      ) : null}
    </PixelFrame>
  );
}
