import { useCallback, useEffect, useRef, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  DedicatedBrowserProfileState,
  FrameVariant,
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

export function DedicatedBrowserProfileCard({
  bridge,
  mobileLocked,
}: DedicatedBrowserProfileCardProps) {
  const [profile, setProfile] = useState<DedicatedBrowserProfileSummary | null>(null);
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
      if (data.configured && data.state !== DedicatedBrowserProfileState.Revoked) {
        await fetchActiveHandoffs(isCurrent);
      } else {
        setHandoffs([]);
      }
    } catch {
      if (isCurrent()) setError("Could not load dedicated browser profile.");
    }
  }, [bridge, fetchActiveHandoffs, mobileLocked]);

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

      {profile?.profile_dir ? (
        <div className="px-muted">Profile path: {profile.profile_dir}</div>
      ) : null}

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
