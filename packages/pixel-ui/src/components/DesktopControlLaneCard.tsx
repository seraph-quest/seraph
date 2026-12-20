import { useCallback, useEffect, useRef, useState } from "react";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import { BadgeTone, ButtonVariant, FrameVariant } from "../types";
import { PixelBadge, PixelButton, PixelFrame } from "./primitives";

export enum InputLaneState {
  Idle = "idle",
  Held = "held",
  Revoked = "revoked",
}

export enum DesktopDriverMode {
  Unconfigured = "unconfigured",
  PairedDaemon = "paired_daemon",
  FakeTest = "fake_test",
}

export enum DesktopMutatingAction {
  Focus = "focus",
  Click = "click",
  TypeText = "type_text",
}

export interface DesktopGrantScopeItem {
  app_id: string;
  allowed_actions: string[];
}

export interface DesktopControlStatusPayload {
  enabled: boolean;
  lane_state: InputLaneState;
  active_holder?: string | null;
  adapter_available: boolean;
  driver_mode?: DesktopDriverMode;
  paired_node_id?: string | null;
  paired_node_platform?: string | null;
  grants: DesktopGrantScopeItem[];
  recent_ledger_count: number;
  in_doubt_count?: number;
}

export interface DesktopApprovalMintReceipt {
  approval_id: string;
  approval_token: string;
  approval_expires_at: number;
  app_id: string;
  action_kind: string;
  element_id: string;
  idempotency_key: string;
}

export interface DesktopLedgerEntryItem {
  idempotency_key: string;
  app_id: string;
  action_kind: string;
  element_id: string;
  text_sha256: string;
  status: string;
  reason?: string;
  created_at: string;
}

function isLaneState(value: unknown): value is InputLaneState {
  return value === InputLaneState.Idle || value === InputLaneState.Held || value === InputLaneState.Revoked;
}

function isDriverMode(value: unknown): value is DesktopDriverMode {
  return (
    value === DesktopDriverMode.Unconfigured
    || value === DesktopDriverMode.PairedDaemon
    || value === DesktopDriverMode.FakeTest
  );
}

function isValidGrant(raw: unknown): raw is DesktopGrantScopeItem {
  if (!raw || typeof raw !== "object") return false;
  const g = raw as Partial<DesktopGrantScopeItem>;
  return (
    typeof g.app_id === "string"
    && Array.isArray(g.allowed_actions)
    && g.allowed_actions.every((action) => typeof action === "string")
  );
}

function isValidStatus(raw: unknown): raw is DesktopControlStatusPayload {
  if (!raw || typeof raw !== "object") return false;
  const c = raw as Partial<DesktopControlStatusPayload>;
  return Boolean(
    typeof c.enabled === "boolean"
    && isLaneState(c.lane_state)
    && (c.active_holder === undefined || c.active_holder === null || typeof c.active_holder === "string")
    && typeof c.adapter_available === "boolean"
    && (c.driver_mode === undefined || isDriverMode(c.driver_mode))
    && (c.paired_node_id === undefined || c.paired_node_id === null || typeof c.paired_node_id === "string")
    && (c.paired_node_platform === undefined || c.paired_node_platform === null || typeof c.paired_node_platform === "string")
    && Array.isArray(c.grants)
    && c.grants.every(isValidGrant)
    && typeof c.recent_ledger_count === "number"
    && Number.isInteger(c.recent_ledger_count)
    && c.recent_ledger_count >= 0
    && (c.in_doubt_count === undefined || (typeof c.in_doubt_count === "number" && Number.isInteger(c.in_doubt_count) && c.in_doubt_count >= 0)),
  );
}

function isValidMintReceipt(raw: unknown): raw is DesktopApprovalMintReceipt {
  if (!raw || typeof raw !== "object") return false;
  const r = raw as Partial<DesktopApprovalMintReceipt>;
  return (
    typeof r.approval_id === "string"
    && typeof r.approval_token === "string"
    && typeof r.approval_expires_at === "number"
    && Number.isInteger(r.approval_expires_at)
    && typeof r.app_id === "string"
    && typeof r.action_kind === "string"
    && typeof r.element_id === "string"
    && typeof r.idempotency_key === "string"
  );
}

function isValidLedgerEntry(raw: unknown): raw is DesktopLedgerEntryItem {
  if (!raw || typeof raw !== "object") return false;
  const e = raw as Partial<DesktopLedgerEntryItem>;
  return (
    typeof e.idempotency_key === "string"
    && typeof e.app_id === "string"
    && typeof e.action_kind === "string"
    && typeof e.element_id === "string"
    && typeof e.text_sha256 === "string"
    && typeof e.status === "string"
    && typeof e.created_at === "string"
    && (e.reason === undefined || typeof e.reason === "string")
  );
}

function laneTone(state: InputLaneState): BadgeTone {
  if (state === InputLaneState.Held) return BadgeTone.Working;
  if (state === InputLaneState.Revoked) return BadgeTone.Blocked;
  return BadgeTone.Off;
}

function isAuthStatus(status: number): boolean {
  return status === 401 || status === 403;
}

async function readStructuredError(resp: Response, fallback: string): Promise<string> {
  try {
    const payload = (await resp.json()) as { detail?: unknown };
    if (payload && typeof payload === "object") {
      if (typeof payload.detail === "string" && payload.detail.trim()) {
        return `${payload.detail.trim()} (HTTP ${resp.status}).`;
      }
      if (payload.detail && typeof payload.detail === "object") {
        const d = payload.detail as { code?: unknown; message?: unknown };
        const msg = typeof d.message === "string" && d.message.trim() ? d.message.trim() : null;
        const code = typeof d.code === "string" && d.code.trim() ? d.code.trim() : null;
        if (msg && code) return `${msg} [${code}] (HTTP ${resp.status}).`;
        if (msg) return `${msg} (HTTP ${resp.status}).`;
        if (code) return `${fallback}: ${code} (HTTP ${resp.status}).`;
      }
    }
  } catch {
    // Non-JSON error body; fall through.
  }
  return `${fallback} (HTTP ${resp.status}).`;
}

export interface DesktopControlLaneCardProps {
  bridge: SeraphHostBridge;
}

export function DesktopControlLaneCard({ bridge }: DesktopControlLaneCardProps) {
  const [status, setStatus] = useState<DesktopControlStatusPayload | null>(null);
  const [entries, setEntries] = useState<DesktopLedgerEntryItem[]>([]);
  const [mobileLocked, setMobileLocked] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showMintForm, setShowMintForm] = useState(false);
  const [mintApprovalId, setMintApprovalId] = useState("");
  const [mintAppId, setMintAppId] = useState("");
  const [mintActionKind, setMintActionKind] = useState<DesktopMutatingAction>(DesktopMutatingAction.Click);
  const [mintElementId, setMintElementId] = useState("");
  const [mintText, setMintText] = useState("");
  const [mintDestructive, setMintDestructive] = useState(false);
  const [mintPreviewSha, setMintPreviewSha] = useState("");
  const [mintIdempotencyKey, setMintIdempotencyKey] = useState("");
  const [mintReceipt, setMintReceipt] = useState<DesktopApprovalMintReceipt | null>(null);
  const [tokenCopied, setTokenCopied] = useState(false);
  const mountedRef = useRef(true);
  const controllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      controllerRef.current?.abort();
    };
  }, []);

  const beginRequest = useCallback((): AbortController => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    return controller;
  }, []);

  const clearMintSensitiveState = useCallback(() => {
    setMintReceipt(null);
    setMintText("");
    setMintPreviewSha("");
    setMintDestructive(false);
    setTokenCopied(false);
  }, []);

  const clearAuthState = useCallback((message: string) => {
    setStatus(null);
    setEntries([]);
    clearMintSensitiveState();
    setShowMintForm(false);
    setError(message);
  }, [clearMintSensitiveState]);

  const fetchLedger = useCallback(
    async (controller: AbortController): Promise<boolean> => {
      const ledgerResp = await bridge.apiFetch("/api/desktop-control/ledger?limit=5", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted) return false;
      if (!ledgerResp.ok) {
        if (isAuthStatus(ledgerResp.status)) {
          clearAuthState("Operator sign-in required for desktop control.");
          return false;
        }
        setEntries([]);
        setError(`Could not load desktop control ledger (HTTP ${ledgerResp.status}).`);
        return true;
      }
      let ledgerData: unknown;
      try {
        ledgerData = await ledgerResp.json();
      } catch {
        if (!mountedRef.current || controller.signal.aborted) return false;
        setEntries([]);
        setError("Desktop control ledger metadata is currently unavailable.");
        return true;
      }
      if (!mountedRef.current || controller.signal.aborted) return false;
      const rawEntries =
        ledgerData && typeof ledgerData === "object"
          ? (ledgerData as { entries?: unknown }).entries
          : undefined;
      if (!Array.isArray(rawEntries) || !rawEntries.every(isValidLedgerEntry)) {
        setEntries([]);
        setError("Desktop control ledger metadata is currently unavailable.");
        return true;
      }
      setEntries(rawEntries);
      return true;
    },
    [bridge, clearAuthState],
  );

  const loadState = useCallback(async () => {
    const controller = beginRequest();
    setBusy(false);
    setLoading(true);
    setError(null);
    try {
      const paired = await isMobilePairingActive(bridge);
      if (!mountedRef.current || controller.signal.aborted) return;
      setMobileLocked(paired);
      if (paired) {
        setStatus(null);
        setEntries([]);
        return;
      }
      const statusResp = await bridge.apiFetch("/api/desktop-control/status", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!statusResp.ok) {
        clearAuthState(
          isAuthStatus(statusResp.status)
            ? "Operator sign-in required for desktop control."
            : `Could not load desktop control status (HTTP ${statusResp.status}).`,
        );
        return;
      }
      let statusData: unknown;
      try {
        statusData = await statusResp.json();
      } catch {
        if (!mountedRef.current || controller.signal.aborted) return;
        clearAuthState("Desktop control metadata is currently unavailable.");
        return;
      }
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!isValidStatus(statusData)) {
        clearAuthState("Desktop control metadata is currently unavailable.");
        return;
      }
      setStatus(statusData);
      await fetchLedger(controller);
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        clearAuthState("Could not load desktop control status due to a network error.");
      }
    } finally {
      if (mountedRef.current && !controller.signal.aborted) {
        setLoading(false);
      }
    }
  }, [beginRequest, bridge, clearAuthState, fetchLedger]);

  useEffect(() => {
    void loadState();
  }, [loadState]);

  const runAction = useCallback(
    async (path: string, actionLabel: string, body?: Record<string, unknown>) => {
      if (busy) return;
      const controller = beginRequest();
      setLoading(false);
      setBusy(true);
      setError(null);
      try {
        const paired = await isMobilePairingActive(bridge);
        if (!mountedRef.current || controller.signal.aborted) return;
        setMobileLocked(paired);
        if (paired) {
          setStatus(null);
          setEntries([]);
          return;
        }
        const resp = await bridge.apiFetch(path, {
          method: "POST",
          cache: "no-store",
          signal: controller.signal,
          ...(body
            ? {
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body),
              }
            : {}),
        });
        if (!mountedRef.current || controller.signal.aborted) return;
        if (!resp.ok) {
          if (isAuthStatus(resp.status)) {
            clearAuthState("Operator sign-in required for desktop control.");
            return;
          }
          setError(`Could not ${actionLabel} (HTTP ${resp.status}).`);
          return;
        }
        let next: unknown;
        try {
          next = await resp.json();
        } catch {
          if (!mountedRef.current || controller.signal.aborted) return;
          setError(`Received malformed response while trying to ${actionLabel}.`);
          return;
        }
        if (!mountedRef.current || controller.signal.aborted) return;
        if (!isValidStatus(next)) {
          setError(`Received malformed response while trying to ${actionLabel}.`);
          return;
        }
        setStatus(next);
        try {
          await fetchLedger(controller);
        } catch {
          if (mountedRef.current && !controller.signal.aborted) {
            setEntries([]);
            setError("Action succeeded, but could not refresh ledger due to a network error.");
          }
        }
      } catch {
        if (mountedRef.current && !controller.signal.aborted) {
          setError(`Could not ${actionLabel} due to a network error.`);
        }
      } finally {
        if (mountedRef.current && !controller.signal.aborted) {
          setBusy(false);
        }
      }
    },
    [beginRequest, bridge, busy, clearAuthState, fetchLedger],
  );

  const handleToggle = () => {
    if (!status) return;
    clearMintSensitiveState();
    void runAction("/api/desktop-control/toggle", "update desktop control", { enabled: !status.enabled });
  };

  const handleRevoke = () => {
    clearMintSensitiveState();
    setShowMintForm(false);
    void runAction("/api/desktop-control/revoke", "revoke desktop control lane");
  };

  const handleReset = () => {
    clearMintSensitiveState();
    void runAction("/api/desktop-control/reset", "reset desktop control lane");
  };

  const handleCopyToken = useCallback(async () => {
    if (!mintReceipt) return;
    try {
      await navigator.clipboard?.writeText(mintReceipt.approval_token);
      if (mountedRef.current) setTokenCopied(true);
    } catch {
      if (mountedRef.current) setError("Could not copy approval token to clipboard.");
    }
  }, [mintReceipt]);

  const handleMintApproval = useCallback(async () => {
    if (busy || !status) return;
    const approvalId = mintApprovalId.trim();
    const appId = (mintAppId.trim() || status.grants[0]?.app_id || "").trim();
    const elementId = mintElementId.trim();
    const idempotencyKey = mintIdempotencyKey.trim();
    const previewSha = mintPreviewSha.trim();
    if (!approvalId || !appId || !elementId || !idempotencyKey) {
      setError("Approval ID, app ID, element ID, and idempotency key are required to mint a token.");
      return;
    }
    if (mintDestructive && !previewSha) {
      setError("Destructive actions require a 64-character screenshot preview SHA-256.");
      return;
    }
    const controller = beginRequest();
    setBusy(true);
    setError(null);
    setMintReceipt(null);
    setTokenCopied(false);
    try {
      const paired = await isMobilePairingActive(bridge);
      if (!mountedRef.current || controller.signal.aborted) return;
      setMobileLocked(paired);
      if (paired) {
        setStatus(null);
        setEntries([]);
        clearMintSensitiveState();
        setShowMintForm(false);
        return;
      }
      const reqBody: Record<string, unknown> = {
        approval_id: approvalId,
        app_id: appId,
        action_kind: mintActionKind,
        element_id: elementId,
        idempotency_key: idempotencyKey,
      };
      if (mintActionKind === DesktopMutatingAction.TypeText && mintText) {
        reqBody.text = mintText;
      }
      if (mintDestructive) {
        reqBody.destructive = true;
        reqBody.screenshot_preview_sha256 = previewSha;
      }
      const resp = await bridge.apiFetch("/api/desktop-control/approvals/mint", {
        method: "POST",
        cache: "no-store",
        signal: controller.signal,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(reqBody),
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!resp.ok) {
        if (resp.status === 401) {
          clearAuthState("Operator sign-in required for desktop control.");
          return;
        }
        setError(await readStructuredError(resp, "Could not mint approval token"));
        return;
      }
      let payload: unknown;
      try {
        payload = await resp.json();
      } catch {
        if (!mountedRef.current || controller.signal.aborted) return;
        setError("Received malformed approval mint response.");
        return;
      }
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!isValidMintReceipt(payload)) {
        setError("Received malformed approval mint response.");
        return;
      }
      setMintReceipt(payload);
      setMintText("");
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        setError("Could not mint approval token due to a network error.");
      }
    } finally {
      if (mountedRef.current && !controller.signal.aborted) {
        setBusy(false);
      }
    }
  }, [
    beginRequest,
    bridge,
    busy,
    clearAuthState,
    clearMintSensitiveState,
    mintActionKind,
    mintAppId,
    mintApprovalId,
    mintDestructive,
    mintElementId,
    mintIdempotencyKey,
    mintPreviewSha,
    mintText,
    status,
  ]);

  const effectiveDriverMode: DesktopDriverMode =
    status?.driver_mode
    ?? (status?.adapter_available ? DesktopDriverMode.PairedDaemon : DesktopDriverMode.Unconfigured);

  return (
    <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="desktop-control-lane-card">
      <div className="px-row-between">
        <strong className="px-label">Desktop Accessibility Control</strong>
        <div className="px-row-gap">
          {!mobileLocked && status ? (
            <PixelBadge tone={laneTone(status.lane_state)}>
              Lane: {status.lane_state}
            </PixelBadge>
          ) : null}
          <PixelButton
            variant={ButtonVariant.Ghost}
            disabled={mobileLocked !== false || loading || busy}
            onClick={() => void loadState()}
          >
            <span>Refresh</span>
          </PixelButton>
        </div>
      </div>

      {mobileLocked === null || (loading && !status && !error) ? (
        <div className="px-muted">Checking desktop control lane...</div>
      ) : mobileLocked ? (
        <div className="px-muted" data-testid="desktop-control-mobile-note">
          Desktop accessibility control is managed on desktop/web.
        </div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
          {error ? (
            <div className="px-muted" role="alert">{error}</div>
          ) : null}
          {status ? (
            <>
              <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                <PixelBadge tone={status.enabled ? BadgeTone.Ready : BadgeTone.Off}>
                  {status.enabled ? "Enabled" : "Off"}
                </PixelBadge>
                <span data-testid="desktop-control-driver-badge">
                  <PixelBadge
                    tone={effectiveDriverMode === DesktopDriverMode.PairedDaemon ? BadgeTone.Ready : BadgeTone.Off}
                  >
                    Driver: {effectiveDriverMode}
                  </PixelBadge>
                </span>
                <PixelBadge tone={status.adapter_available ? BadgeTone.Ready : BadgeTone.Off}>
                  {status.adapter_available ? "Adapter Ready" : "No Platform Adapter"}
                </PixelBadge>
                {status.paired_node_id ? (
                  <span data-testid="desktop-control-paired-node">
                    <PixelBadge tone={BadgeTone.Ready}>
                      Node: {status.paired_node_id}
                      {status.paired_node_platform ? ` (${status.paired_node_platform})` : ""}
                    </PixelBadge>
                  </span>
                ) : null}
                {status.active_holder ? (
                  <PixelBadge tone={BadgeTone.Working}>Holder: {status.active_holder}</PixelBadge>
                ) : null}
                {typeof status.in_doubt_count === "number" && status.in_doubt_count > 0 ? (
                  <PixelBadge tone={BadgeTone.Blocked}>In-doubt: {status.in_doubt_count}</PixelBadge>
                ) : null}
              </div>
              <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                <PixelButton
                  variant={status.enabled ? ButtonVariant.Secondary : ButtonVariant.Primary}
                  disabled={busy || status.lane_state === InputLaneState.Revoked}
                  onClick={handleToggle}
                >
                  <span>{status.enabled ? "Turn Off" : "Turn On"}</span>
                </PixelButton>
                {status.enabled && status.lane_state !== InputLaneState.Revoked ? (
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    disabled={busy}
                    onClick={() => {
                      if (!mintAppId && status.grants[0]?.app_id) {
                        setMintAppId(status.grants[0].app_id);
                      }
                      setShowMintForm((prev) => !prev);
                    }}
                  >
                    <span>{showMintForm ? "Hide Mint Approval" : "Mint Approval"}</span>
                  </PixelButton>
                ) : null}
                {status.lane_state === InputLaneState.Revoked ? (
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    disabled={busy}
                    onClick={handleReset}
                  >
                    <span>Reset Lane</span>
                  </PixelButton>
                ) : null}
                <PixelButton
                  variant={ButtonVariant.Danger}
                  disabled={busy}
                  onClick={handleRevoke}
                >
                  <span>Revoke &amp; Stop</span>
                </PixelButton>
              </div>
              {showMintForm && status.enabled && status.lane_state !== InputLaneState.Revoked ? (
                <div
                  style={{ display: "flex", flexDirection: "column", gap: "6px" }}
                  data-testid="desktop-control-mint-form"
                >
                  <input
                    className="px-input"
                    aria-label="Approval ID"
                    placeholder="Approved request ID"
                    value={mintApprovalId}
                    onChange={(e) => setMintApprovalId(e.target.value)}
                  />
                  <input
                    className="px-input"
                    aria-label="Approval App ID"
                    placeholder="com.example.notes"
                    value={mintAppId}
                    onChange={(e) => setMintAppId(e.target.value)}
                  />
                  <select
                    className="px-input"
                    aria-label="Approval Action"
                    value={mintActionKind}
                    onChange={(e) => setMintActionKind(e.target.value as DesktopMutatingAction)}
                  >
                    <option value={DesktopMutatingAction.Focus}>focus</option>
                    <option value={DesktopMutatingAction.Click}>click</option>
                    <option value={DesktopMutatingAction.TypeText}>type_text</option>
                  </select>
                  <input
                    className="px-input"
                    aria-label="Approval Element ID"
                    placeholder="save-1"
                    value={mintElementId}
                    onChange={(e) => setMintElementId(e.target.value)}
                  />
                  {mintActionKind === DesktopMutatingAction.TypeText ? (
                    <input
                      className="px-input"
                      aria-label="Approval Text"
                      placeholder="Exact text to type"
                      value={mintText}
                      onChange={(e) => setMintText(e.target.value)}
                    />
                  ) : null}
                  <label className="px-row-gap">
                    <input
                      type="checkbox"
                      aria-label="Destructive Action"
                      checked={mintDestructive}
                      onChange={(e) => setMintDestructive(e.target.checked)}
                    />
                    <span className="px-muted">Destructive action (requires screenshot preview SHA-256)</span>
                  </label>
                  {mintDestructive ? (
                    <input
                      className="px-input"
                      aria-label="Screenshot Preview SHA-256"
                      placeholder="64-char hex screenshot preview digest"
                      value={mintPreviewSha}
                      onChange={(e) => setMintPreviewSha(e.target.value)}
                    />
                  ) : null}
                  <input
                    className="px-input"
                    aria-label="Approval Idempotency Key"
                    placeholder="action-key-1"
                    value={mintIdempotencyKey}
                    onChange={(e) => setMintIdempotencyKey(e.target.value)}
                  />
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={busy}
                      onClick={() => void handleMintApproval()}
                    >
                      <span>Confirm Mint</span>
                    </PixelButton>
                  </div>
                </div>
              ) : null}
              {mintReceipt ? (
                <div
                  style={{ display: "flex", flexDirection: "column", gap: "6px" }}
                  role="status"
                  data-testid="desktop-control-mint-receipt"
                >
                  <div className="px-muted">
                    Minted single-use approval for {mintReceipt.app_id}/{mintReceipt.action_kind} (expires {mintReceipt.approval_expires_at}).
                  </div>
                  <code data-testid="desktop-control-mint-token">{mintReceipt.approval_token}</code>
                  <div className="px-row-gap">
                    <PixelButton variant={ButtonVariant.Secondary} onClick={() => void handleCopyToken()}>
                      <span>{tokenCopied ? "Copied Token" : "Copy Token"}</span>
                    </PixelButton>
                    <PixelButton variant={ButtonVariant.Ghost} onClick={clearMintSensitiveState}>
                      <span>Clear Token</span>
                    </PixelButton>
                  </div>
                </div>
              ) : null}
              {status.grants.length === 0 ? (
                <div className="px-muted">No app grants configured.</div>
              ) : (
                <ul className="px-list">
                  {status.grants.map((g) => (
                    <li key={g.app_id} className="px-muted">
                      {g.app_id}: {g.allowed_actions.join(", ")}
                    </li>
                  ))}
                </ul>
              )}
              {entries.length > 0 ? (
                <div className="px-muted" data-testid="desktop-control-ledger-summary">
                  Recent actions: {entries.map((e) => `${e.app_id}/${e.action_kind} (${e.status})`).join(" · ")}
                </div>
              ) : null}
            </>
          ) : null}
        </div>
      )}
    </PixelFrame>
  );
}
