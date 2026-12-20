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
    } catch {
      if (isCurrent()) setError("Could not load dedicated browser profile.");
    }
  }, [bridge, mobileLocked]);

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
