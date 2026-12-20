import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  CheckupActionKind,
  CheckupStatus,
  FrameVariant,
  PixelIconName,
  type CheckupReport,
  type CheckupRow,
} from "../types";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface CheckupPanelProps {
  bridge: SeraphHostBridge;
  onOpenSetup?: () => void;
  onOpenModelSettings?: () => void;
  onOpenArmory?: () => void;
  onOpenSettings?: () => void;
}

function rowBadgeTone(status: string): BadgeTone {
  switch (status) {
    case CheckupStatus.Ok:
      return BadgeTone.Ready;
    case CheckupStatus.Fail:
      return BadgeTone.Blocked;
    case CheckupStatus.Warn:
    default:
      return BadgeTone.NeedsYou;
  }
}

function rowStatusLabel(status: string): string {
  switch (status) {
    case CheckupStatus.Ok:
      return "OK";
    case CheckupStatus.Fail:
      return "Needs Fix";
    case CheckupStatus.Warn:
    default:
      return "Check";
  }
}

export function CheckupPanel({
  bridge,
  onOpenSetup,
  onOpenModelSettings,
  onOpenArmory,
  onOpenSettings,
}: CheckupPanelProps) {
  const [mobileLocked, setMobileLocked] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [report, setReport] = useState<CheckupReport | null>(null);
  const seqRef = useRef(0);

  const runCheckup = useCallback(async () => {
    const seq = ++seqRef.current;
    const isCurrent = () => seq === seqRef.current;
    setLoading(true);
    setError(null);
    try {
      const paired = await isMobilePairingActive(bridge);
      if (!isCurrent()) return;
      setMobileLocked(paired);
      if (paired) {
        setReport(null);
        return;
      }
      const resp = await bridge.apiFetch("/api/operator/checkup", { cache: "no-store" });
      if (!isCurrent()) return;
      if (!resp.ok) {
        setError(
          resp.status === 401 || resp.status === 403
            ? "Sign in with your Seraph password to run the health checkup."
            : `Could not run health checkup (HTTP ${resp.status}).`,
        );
        return;
      }
      const data = (await resp.json()) as CheckupReport;
      if (isCurrent()) setReport(data);
    } catch {
      if (isCurrent()) setError("Could not reach your Seraph host to run the health checkup.");
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [bridge]);

  useEffect(() => {
    void runCheckup();
    return () => {
      seqRef.current += 1;
    };
  }, [runCheckup]);

  const handleRowAction = (row: CheckupRow) => {
    switch (row.action) {
      case CheckupActionKind.OpenSetup:
        onOpenSetup?.();
        break;
      case CheckupActionKind.OpenModelSettings:
        onOpenModelSettings?.();
        break;
      case CheckupActionKind.OpenArmory:
        onOpenArmory?.();
        break;
      case CheckupActionKind.OpenSettings:
        onOpenSettings?.();
        break;
      case CheckupActionKind.RetryCheckup:
        void runCheckup();
        break;
      default:
        break;
    }
  };

  if (mobileLocked) {
    return (
      <PixelFrame className="px-editor-card" data-testid="checkup-mobile-lockout">
        <div className="px-muted">
          The system checkup is available on desktop/web while mobile pairing is active.
        </div>
      </PixelFrame>
    );
  }

  return (
    <div className="px-sidebar-stack" data-testid="checkup-panel">
      <div className="px-row-between">
        <div className="px-row-gap">
          <span className="px-label">System Checkup</span>
          {report ? (
            <PixelBadge tone={rowBadgeTone(report.overall_status)}>
              {rowStatusLabel(report.overall_status)}
            </PixelBadge>
          ) : null}
        </div>
        <PixelButton
          variant={ButtonVariant.Secondary}
          disabled={loading}
          onClick={() => void runCheckup()}
        >
          <PixelIcon name={PixelIconName.Refresh} />
          <span>{loading ? "Checking..." : "Run Again"}</span>
        </PixelButton>
      </div>

      <div className="px-muted">
        Read-only health check — makes no changes and sends no AI requests.
      </div>

      {error ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted">{error}</div>
        </PixelFrame>
      ) : null}

      {report ? (
        <>
          <ul className="px-list">
            {report.rows.map((row) => (
              <li key={row.id} className="px-list-item" data-testid={`checkup-row-${row.id}`}>
                <div className="px-row-between">
                  <strong>{row.label}</strong>
                  <PixelBadge tone={rowBadgeTone(row.status)}>
                    {rowStatusLabel(row.status)}
                  </PixelBadge>
                </div>
                <div className="px-muted">{row.summary}</div>
                {row.action !== CheckupActionKind.None && row.action_label ? (
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      onClick={() => handleRowAction(row)}
                    >
                      <span>{row.action_label}</span>
                    </PixelButton>
                  </div>
                ) : null}
              </li>
            ))}
          </ul>

          {report.technical_details ? (
            <details data-testid="checkup-technical-details">
              <summary className="px-label" style={{ cursor: "pointer" }}>
                Technical details
              </summary>
              <pre
                className="px-muted"
                style={{
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                  marginTop: "0.5rem",
                  fontSize: "0.75rem",
                }}
              >
                {JSON.stringify(report.technical_details, null, 2)}
              </pre>
            </details>
          ) : null}
        </>
      ) : !loading && !error ? (
        <div className="px-muted">No checkup results yet.</div>
      ) : null}
    </div>
  );
}
