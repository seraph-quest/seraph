import { useCallback, useEffect, useRef, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  MeshDispatchAction,
  MeshDispatchStatus,
  MeshNodeKind,
  MeshNodeStatus,
  PixelIconName,
  type DeviceMeshSnapshot,
  type MeshDispatchResponse,
  type MeshNodeSummary,
} from "../types";
import { humanizeError } from "../lib/humanErrors";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface DeviceMeshGridProps {
  bridge: SeraphHostBridge;
  mobileLocked: boolean | null;
}

function nodeStatusTone(status: MeshNodeStatus): BadgeTone {
  switch (status) {
    case MeshNodeStatus.Online:
      return BadgeTone.Ready;
    case MeshNodeStatus.Stale:
      return BadgeTone.NeedsYou;
    case MeshNodeStatus.Revoked:
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

function nodeKindLabel(kind: MeshNodeKind): string {
  switch (kind) {
    case MeshNodeKind.CoreHost:
      return "Core Host";
    case MeshNodeKind.DesktopDaemon:
      return "Desktop Daemon";
    case MeshNodeKind.CoachPhone:
      return "iPhone";
    default:
      return "Node Adapter";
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

function formatSpool(bytes: number, count: number): string {
  if (count <= 0) return "";
  const kb = (bytes / 1024).toFixed(1);
  return `${count} queued (${kb} KiB)`;
}

export function DeviceMeshGrid({ bridge, mobileLocked }: DeviceMeshGridProps) {
  const [snapshot, setSnapshot] = useState<DeviceMeshSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const scopeSeqRef = useRef(0);

  useEffect(() => {
    scopeSeqRef.current += 1;
  }, [bridge, mobileLocked]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
      scopeSeqRef.current += 1;
    };
  }, []);

  const loadMesh = useCallback(async () => {
    if (mobileLocked !== false) return;
    const seq = ++loadSeqRef.current;
    const isCurrent = () => mountedRef.current && loadSeqRef.current === seq;
    setLoading(true);
    setError(null);
    try {
      const resp = await bridge.apiFetch("/api/nodes/mesh", { cache: "no-store" });
      if (!isCurrent()) return;
      if (!resp.ok) {
        setError(await readErrorText(resp, "Could not load device mesh"));
        return;
      }
      const data = (await resp.json()) as DeviceMeshSnapshot;
      if (!isCurrent()) return;
      setSnapshot(data);
    } catch {
      if (isCurrent()) setError("Could not load device mesh due to a network error.");
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [bridge, mobileLocked]);

  useEffect(() => {
    if (mobileLocked === false) {
      void loadMesh();
    }
  }, [mobileLocked, loadMesh]);

  const handlePing = async (node: MeshNodeSummary) => {
    if (mobileLocked !== false) return;
    const scope = scopeSeqRef.current;
    const isScopeCurrent = () => mountedRef.current && scopeSeqRef.current === scope;
    setBusyKey(`ping:${node.node_id}`);
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch(`/api/nodes/mesh/${encodeURIComponent(node.node_id)}/dispatch`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: MeshDispatchAction.Ping }),
      });
      if (!isScopeCurrent()) return;
      if (!resp.ok) {
        setError(await readErrorText(resp, `Ping failed for '${node.label}'`));
        return;
      }
      const data = (await resp.json()) as MeshDispatchResponse;
      if (!isScopeCurrent()) return;
      setNotice(
        data.status === MeshDispatchStatus.Completed
          ? `Pinged '${node.label}': ${data.node_status}.`
          : `Status check for '${node.label}': ${data.node_status} (${data.reason_code ?? data.status}).`,
      );
    } catch {
      if (isScopeCurrent()) setError(`Ping failed for '${node.label}' due to a network error.`);
    } finally {
      if (isScopeCurrent()) setBusyKey(null);
    }
  };

  const handleRevoke = async (node: MeshNodeSummary) => {
    if (mobileLocked !== false || !node.can_revoke) return;
    const scope = scopeSeqRef.current;
    const isScopeCurrent = () => mountedRef.current && scopeSeqRef.current === scope;
    setBusyKey(`revoke:${node.node_id}`);
    setError(null);
    setNotice(null);
    try {
      const path =
        node.kind === MeshNodeKind.CoachPhone && node.pairing_id
          ? `/api/nodes/pairings/coach-phone/${encodeURIComponent(node.pairing_id)}/revoke`
          : "/api/nodes/pairings/desktop-daemon/revoke";
      const payload =
        node.kind === MeshNodeKind.DesktopDaemon && node.pairing_id
          ? { pairing_id: node.pairing_id }
          : {};
      const resp = await bridge.apiFetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!isScopeCurrent()) return;
      if (!resp.ok) {
        setError(await readErrorText(resp, `Failed to revoke '${node.label}'`));
        return;
      }
      setNotice(`Revoked '${node.label}'.`);
      await loadMesh();
    } catch {
      if (isScopeCurrent()) setError(`Failed to revoke '${node.label}' due to a network error.`);
    } finally {
      if (isScopeCurrent()) setBusyKey(null);
    }
  };

  if (mobileLocked !== false) {
    return null;
  }

  const nodes = snapshot?.nodes ?? [];

  return (
    <PixelFrame variant={FrameVariant.Gold} className="px-editor-card" data-testid="device-mesh-grid">
      <div className="px-row-between">
        <div className="px-row-gap">
          <span className="px-label">Device Mesh</span>
          {snapshot ? (
            <PixelBadge tone={snapshot.online_count > 0 ? BadgeTone.Ready : BadgeTone.Off}>
              {snapshot.online_count}/{snapshot.total_count} online
            </PixelBadge>
          ) : null}
        </div>
        <PixelButton
          variant={ButtonVariant.Ghost}
          disabled={loading || busyKey !== null}
          onClick={() => void loadMesh()}
        >
          <PixelIcon name={PixelIconName.Refresh} />
          <span>Refresh Mesh</span>
        </PixelButton>
      </div>

      {error ? (
        <div className="px-row-between" role="alert" data-testid="device-mesh-error">
          <span className="px-muted">{error}</span>
          {!snapshot ? (
            <PixelButton
              variant={ButtonVariant.Secondary}
              disabled={loading}
              onClick={() => void loadMesh()}
            >
              <span>Retry</span>
            </PixelButton>
          ) : null}
        </div>
      ) : null}
      {notice ? (
        <div className="px-muted" role="status" data-testid="device-mesh-notice">
          {notice}
        </div>
      ) : null}

      {loading && !snapshot ? (
        <div className="px-muted">Loading device mesh…</div>
      ) : nodes.length === 0 ? (
        <div className="px-muted">No devices found in mesh.</div>
      ) : (
        <div
          className="px-editor-grid"
          style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(240px, 1fr))", gap: "0.75rem" }}
        >
          {nodes.map((node) => {
            const spoolLabel = formatSpool(node.spool_bytes, node.spool_count);
            return (
              <PixelFrame
                key={node.node_id}
                className="px-editor-card"
                data-testid={`mesh-node-${node.node_id}`}
              >
                <div className="px-row-between">
                  <strong>{node.label}</strong>
                  <PixelBadge tone={nodeStatusTone(node.status)}>{node.status}</PixelBadge>
                </div>
                <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                  <PixelBadge tone={BadgeTone.Off}>{nodeKindLabel(node.kind)}</PixelBadge>
                  <PixelBadge tone={BadgeTone.Off}>{node.platform}</PixelBadge>
                  {node.action_authority ? (
                    <PixelBadge tone={BadgeTone.Working}>exec</PixelBadge>
                  ) : null}
                </div>
                {node.last_seen_at ? (
                  <div className="px-muted">Last seen: {node.last_seen_at}</div>
                ) : null}
                {node.degraded_state ? (
                  <div className="px-muted" style={{ color: "var(--px-warn)" }}>
                    Degraded: {node.degraded_state}
                  </div>
                ) : null}
                {spoolLabel ? <div className="px-muted">Spool: {spoolLabel}</div> : null}
                {node.mcp_servers.length > 0 ? (
                  <div className="px-muted">MCP: {node.mcp_servers.join(", ")}</div>
                ) : null}
                {node.capabilities.length > 0 ? (
                  <div className="px-muted">Capabilities: {node.capabilities.join(", ")}</div>
                ) : null}
                <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                  {node.can_dispatch && !node.revoked && node.paired ? (
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null}
                      onClick={() => void handlePing(node)}
                    >
                      <span>{node.status === MeshNodeStatus.Online ? "Ping" : "Check Status"}</span>
                    </PixelButton>
                  ) : null}
                  {node.can_revoke && !node.revoked ? (
                    <PixelButton
                      variant={ButtonVariant.Danger}
                      disabled={busyKey !== null}
                      onClick={() => void handleRevoke(node)}
                    >
                      <span>Revoke</span>
                    </PixelButton>
                  ) : null}
                </div>
              </PixelFrame>
            );
          })}
        </div>
      )}
    </PixelFrame>
  );
}
