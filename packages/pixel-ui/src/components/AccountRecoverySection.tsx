import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
} from "../types";
import { type SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

interface OperatorSessionPayload {
  session_id?: string;
  operator_identity_id?: string | null;
  auth_mode?: string;
  local_no_login?: boolean;
}

export interface AccountRecoverySectionProps {
  bridge: SeraphHostBridge;
  mobileLocked?: boolean | null;
  focused?: boolean;
  onRevoked?: () => void;
}

function mapOwnershipErrorCode(code: string | null, fallback: string): string {
  switch (code) {
    case "ownership_proof_required":
      return "This login has no private ownership proof. Earlier records remain protected.";
    case "login_rate_limited":
      return "Too many ownership attempts. Wait a minute and try again.";
    case "local_no_login_active":
    case "local_no_login_credential_change_forbidden":
      return "Account ownership changes are disabled in local no-login mode.";
    case "ownership_storage_unavailable":
      return "Ownership storage is temporarily unavailable. Retry in a moment.";
    default:
      return code ? `${fallback} (${code})` : fallback;
  }
}

async function readOwnershipError(resp: Response, fallback: string): Promise<string> {
  try {
    const body = (await resp.json()) as { detail?: unknown; message?: unknown };
    if (body.detail && typeof body.detail === "object") {
      const code = (body.detail as { code?: unknown }).code;
      if (typeof code === "string" && code.trim()) {
        return mapOwnershipErrorCode(code.trim(), fallback);
      }
    }
    if (typeof body.detail === "string" && body.detail.trim()) {
      return mapOwnershipErrorCode(body.detail.trim(), fallback);
    }
    if (typeof body.message === "string" && body.message.trim()) {
      return body.message.trim();
    }
  } catch {
    // Ignore non-JSON error responses.
  }
  return `${fallback} (HTTP ${resp.status})`;
}

export function AccountRecoverySection({
  bridge,
  mobileLocked = false,
  focused = false,
  onRevoked,
}: AccountRecoverySectionProps) {
  const [session, setSession] = useState<OperatorSessionPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [recoveryCode, setRecoveryCode] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [revokeConfirmed, setRevokeConfirmed] = useState(false);
  const sectionRef = useRef<HTMLDivElement | null>(null);
  const loadSeqRef = useRef(0);

  const loadSession = useCallback(async () => {
    if (mobileLocked !== false) return;
    const seq = ++loadSeqRef.current;
    const isCurrent = () => seq === loadSeqRef.current;
    setLoading(true);
    setError(null);
    try {
      const resp = await bridge.apiFetch("/api/auth/session", { cache: "no-store" });
      if (!isCurrent()) return;
      if (!resp.ok) {
        setError(await readOwnershipError(resp, "Failed to check account ownership status"));
        return;
      }
      const data = (await resp.json()) as OperatorSessionPayload;
      if (isCurrent()) {
        setSession(data);
      }
    } catch {
      if (isCurrent()) {
        setError("Failed to check account ownership status due to a network error.");
      }
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [bridge, mobileLocked]);

  useEffect(() => {
    if (mobileLocked !== false) return;
    void loadSession();
    return () => {
      loadSeqRef.current += 1;
    };
  }, [mobileLocked, loadSession]);

  useEffect(() => {
    if (focused && sectionRef.current && typeof sectionRef.current.scrollIntoView === "function") {
      sectionRef.current.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [focused]);

  if (mobileLocked !== false) {
    return null;
  }

  const enrolled = Boolean(session?.operator_identity_id);
  const isLocalNoLogin = Boolean(session?.local_no_login);

  const handleEnroll = async () => {
    setBusyAction("enroll");
    setError(null);
    setNotice(null);
    setCopied(false);
    try {
      const resp = await bridge.apiFetch("/api/auth/ownership/enroll", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!resp.ok) {
        setError(await readOwnershipError(resp, "Could not set up account ownership"));
        return;
      }
      const data = (await resp.json()) as { operator_identity_id?: string; recovery_code?: string };
      if (typeof data.recovery_code === "string" && data.recovery_code.trim()) {
        setRecoveryCode(data.recovery_code.trim());
      }
      setNotice("Account ownership is now active. Save your one-time recovery code now.");
      await loadSession();
    } catch {
      setError("Could not set up account ownership due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleRotateCode = async () => {
    setBusyAction("rotate");
    setError(null);
    setNotice(null);
    setCopied(false);
    try {
      const resp = await bridge.apiFetch("/api/auth/ownership/recovery-code", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!resp.ok) {
        setError(await readOwnershipError(resp, "Could not rotate recovery code"));
        return;
      }
      const data = (await resp.json()) as { recovery_code?: string };
      if (typeof data.recovery_code === "string" && data.recovery_code.trim()) {
        setRecoveryCode(data.recovery_code.trim());
      }
      setNotice("Previous unused recovery codes were revoked. Save this replacement code now.");
    } catch {
      setError("Could not rotate recovery code due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleRevoke = async () => {
    if (!revokeConfirmed) return;
    setBusyAction("revoke");
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch("/api/auth/ownership/revoke", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!resp.ok) {
        setError(await readOwnershipError(resp, "Could not revoke account ownership"));
        return;
      }
      setRecoveryCode(null);
      setRevokeConfirmed(false);
      setSession((prev) => (prev ? { ...prev, operator_identity_id: null } : null));
      setNotice("Account ownership credentials and active sessions were revoked. Sign in again to continue.");
      onRevoked?.();
    } catch {
      setError("Could not revoke account ownership due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleCopyCode = async () => {
    if (!recoveryCode) return;
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(recoveryCode);
        setCopied(true);
      } else {
        setError("Clipboard unavailable. Copy the recovery code manually.");
      }
    } catch {
      setError("Could not copy recovery code to clipboard. Copy it manually.");
    }
  };

  return (
    <div ref={sectionRef} data-testid="account-recovery-section" data-focused={focused ? "true" : undefined}>
      <PixelFrame
        className={`px-editor-card${focused ? " px-editor-card--focused" : ""}`}
      >
        <div className="px-row-between">
          <strong>Account Ownership & Recovery</strong>
          <PixelBadge
            tone={
              isLocalNoLogin
                ? BadgeTone.Working
                : enrolled
                  ? BadgeTone.Ready
                  : BadgeTone.NeedsYou
            }
          >
            {isLocalNoLogin ? "Local No-Login" : enrolled ? "Enrolled" : "Not Set Up"}
          </PixelBadge>
        </div>

        <div className="px-muted">
          Account ownership links this sign-in to a private identity so your connectors (like GitHub Activity) and historical records stay recoverable across logins.
        </div>

        {notice ? (
          <div className="px-muted" role="status" data-testid="account-recovery-notice">
            {notice}
          </div>
        ) : null}

        {error ? (
          <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
            <div className="px-muted" role="alert" data-testid="account-recovery-error">
              {error}
            </div>
          </PixelFrame>
        ) : null}

        {loading && !session ? (
          <div className="px-muted">Checking account ownership…</div>
        ) : isLocalNoLogin ? (
          <div className="px-muted">
            Running in local no-login mode. Ownership enrollment applies when operator authentication is enabled.
          </div>
        ) : !enrolled ? (
          <div className="px-sidebar-stack">
            <div className="px-muted">
              Set up account ownership in one click to enroll this authenticated session and generate a one-time recovery code.
            </div>
            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Primary}
                disabled={busyAction !== null}
                onClick={() => void handleEnroll()}
              >
                <PixelIcon name={PixelIconName.Shield} />
                <span>{busyAction === "enroll" ? "Setting up…" : "Set up account ownership"}</span>
              </PixelButton>
            </div>
          </div>
        ) : (
          <div className="px-sidebar-stack">
            <div className="px-muted">
              Your account recovery link is active.
            </div>
            <details className="px-muted">
              <summary style={{ cursor: "pointer" }}>Advanced details</summary>
              <div>
                Ownership identity: <code>{session?.operator_identity_id}</code>
              </div>
            </details>
            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Secondary}
                disabled={busyAction !== null}
                onClick={() => void handleRotateCode()}
              >
                <PixelIcon name={PixelIconName.Refresh} />
                <span>{busyAction === "rotate" ? "Rotating…" : "Rotate recovery code"}</span>
              </PixelButton>
            </div>

            <div className="px-sidebar-stack">
              <label className="px-row-gap">
                <input
                  type="checkbox"
                  aria-label="Confirm revoke account ownership"
                  checked={revokeConfirmed}
                  disabled={busyAction !== null}
                  onChange={(e) => setRevokeConfirmed(e.target.checked)}
                />
                <span className="px-muted">
                  Remove this account link and sign out all active devices
                </span>
              </label>
              <div className="px-row-gap">
                <PixelButton
                  variant={ButtonVariant.Danger}
                  disabled={busyAction !== null || !revokeConfirmed}
                  onClick={() => void handleRevoke()}
                >
                  <span>{busyAction === "revoke" ? "Revoking…" : "Revoke"}</span>
                </PixelButton>
              </div>
            </div>
          </div>
        )}

        {recoveryCode ? (
          <PixelFrame variant={FrameVariant.Gold} className="px-editor-card" data-testid="recovery-code-box">
            <div className="px-sidebar-stack" role="status">
              <strong>Save this code now</strong>
              <div className="px-muted">
                This one-time recovery code is shown only once and is never stored in browser storage. Keep it private.
              </div>
              <code data-testid="recovery-code-value">{recoveryCode}</code>
              <div className="px-row-gap">
                <PixelButton
                  variant={ButtonVariant.Primary}
                  onClick={() => void handleCopyCode()}
                >
                  <PixelIcon name={PixelIconName.Check} />
                  <span>{copied ? "Copied" : "Copy Recovery Code"}</span>
                </PixelButton>
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => {
                    setRecoveryCode(null);
                    setCopied(false);
                  }}
                >
                  <span>Dismiss</span>
                </PixelButton>
              </div>
            </div>
          </PixelFrame>
        ) : null}
      </PixelFrame>
    </div>
  );
}
