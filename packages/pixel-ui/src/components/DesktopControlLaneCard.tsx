import { useCallback, useEffect, useRef, useState } from "react";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import { BadgeTone, ButtonVariant, FrameVariant } from "../types";
import { PixelBadge, PixelButton, PixelFrame } from "./primitives";

export enum InputLaneState {
  Idle = "idle",
  Held = "held",
  Revoked = "revoked",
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
  grants: DesktopGrantScopeItem[];
  recent_ledger_count: number;
  in_doubt_count?: number;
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
    && Array.isArray(c.grants)
    && c.grants.every(isValidGrant)
    && typeof c.recent_ledger_count === "number"
    && Number.isInteger(c.recent_ledger_count)
    && c.recent_ledger_count >= 0
    && (c.in_doubt_count === undefined || (typeof c.in_doubt_count === "number" && Number.isInteger(c.in_doubt_count) && c.in_doubt_count >= 0)),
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

  const clearAuthState = useCallback((message: string) => {
    setStatus(null);
    setEntries([]);
    setError(message);
  }, []);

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
    void runAction("/api/desktop-control/toggle", "update desktop control", { enabled: !status.enabled });
  };

  const handleRevoke = () => {
    void runAction("/api/desktop-control/revoke", "revoke desktop control lane");
  };

  const handleReset = () => {
    void runAction("/api/desktop-control/reset", "reset desktop control lane");
  };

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
                <PixelBadge tone={status.adapter_available ? BadgeTone.Ready : BadgeTone.Off}>
                  {status.adapter_available ? "Adapter Ready" : "No Platform Adapter"}
                </PixelBadge>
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
