import { useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  GrantScope,
  LowRiskActionKind,
  PixelIconName,
  WriteRiskTier,
  type ActionApprovalCardPayload,
  type ActionApprovalDecisionOptions,
} from "../types";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon, PixelInput } from "./primitives";

const HEX_SHA256_RE = /^[0-9a-f]{64}$/;

const LOW_RISK_ACTION_KINDS: ReadonlySet<string> = new Set<string>(
  Object.values(LowRiskActionKind),
);

export function isLowRiskGrantActionEligible(
  riskTier: WriteRiskTier | string | null | undefined,
  actionKind: string | null | undefined,
): boolean {
  return (
    riskTier === WriteRiskTier.LowRiskReversible
    && typeof actionKind === "string"
    && LOW_RISK_ACTION_KINDS.has(actionKind)
  );
}

export function isLowRiskGrantEligible(card: ActionApprovalCardPayload): boolean {
  return isLowRiskGrantActionEligible(card.risk_tier, card.action_kind);
}

export interface SessionLowRiskOptInProps {
  approvalId: string;
  actionKind: string;
  busy?: boolean;
  rememberForSession: boolean;
  noteVaultRoot: string;
  onToggleRemember: (checked: boolean) => void;
  onChangeNoteVaultRoot: (value: string) => void;
}

export function SessionLowRiskOptIn({
  approvalId,
  actionKind,
  busy = false,
  rememberForSession,
  noteVaultRoot,
  onToggleRemember,
  onChangeNoteVaultRoot,
}: SessionLowRiskOptInProps) {
  const requiresNoteVaultRoot =
    rememberForSession && actionKind === LowRiskActionKind.BoundedLocalNoteAppend;
  const missingRequiredVaultRoot =
    requiresNoteVaultRoot && noteVaultRoot.trim().length === 0;

  return (
    <div className="px-action-approval-session-grant" data-testid="action-approval-session-grant-section">
      <label className="px-row-gap" style={{ cursor: "pointer", fontSize: "0.85rem" }}>
        <input
          type="checkbox"
          checked={rememberForSession}
          disabled={busy}
          data-testid="action-approval-session-grant-checkbox"
          onChange={(e) => onToggleRemember(e.target.checked)}
        />
        <span>Remember low-risk reversible actions for this session</span>
      </label>
      {requiresNoteVaultRoot ? (
        <div style={{ marginTop: "0.4rem" }}>
          <label className="px-label" htmlFor={`note-vault-root-${approvalId}`}>
            Note vault root directory
          </label>
          <PixelInput
            id={`note-vault-root-${approvalId}`}
            type="text"
            aria-label="Note vault root directory"
            data-testid="action-approval-note-vault-root-input"
            placeholder="/absolute/path/to/notes"
            value={noteVaultRoot}
            disabled={busy}
            onChange={(e) => onChangeNoteVaultRoot(e.target.value)}
          />
          {missingRequiredVaultRoot ? (
            <div className="px-muted" data-testid="action-approval-note-vault-root-hint">
              Enter an absolute note vault root directory to remember note appends.
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

const CONNECTOR_LABELS: Readonly<Record<string, string>> = {
  slack: "Slack",
  m365: "Microsoft 365",
  gmail: "Gmail",
  google_calendar: "Google Calendar",
  github: "GitHub",
  forgejo: "Forgejo",
};

export function formatTruncatedDigest(digest: string): string {
  const clean = digest.trim().toLowerCase();
  if (clean.length <= 20) return clean;
  return `${clean.slice(0, 12)}…${clean.slice(-6)}`;
}

function riskBadgeTone(tier: WriteRiskTier): BadgeTone {
  switch (tier) {
    case WriteRiskTier.Destructive:
      return BadgeTone.Blocked;
    case WriteRiskTier.ExternalMutation:
      return BadgeTone.NeedsYou;
    case WriteRiskTier.LowRiskReversible:
      return BadgeTone.Ready;
  }
}

function riskTierLabel(tier: WriteRiskTier): string {
  switch (tier) {
    case WriteRiskTier.Destructive:
      return "Destructive";
    case WriteRiskTier.ExternalMutation:
      return "External Mutation";
    case WriteRiskTier.LowRiskReversible:
      return "Low Risk Reversible";
  }
}

function grantScopeLabel(scope: GrantScope): string {
  switch (scope) {
    case GrantScope.ExactPayloadOnce:
      return "Exact Approval (Once)";
    case GrantScope.SessionLowRisk:
      return "Session Low-Risk";
  }
}

export interface ActionApprovalCardProps {
  card: ActionApprovalCardPayload;
  busy?: boolean;
  mobileLocked?: boolean;
  resolved?: boolean;
  errorMessage?: string | null;
  onApprove: (card: ActionApprovalCardPayload, options?: ActionApprovalDecisionOptions) => void;
  onDiscard: (card: ActionApprovalCardPayload) => void;
}

export function ActionApprovalCard({
  card,
  busy = false,
  mobileLocked = false,
  resolved = false,
  errorMessage = null,
  onApprove,
  onDiscard,
}: ActionApprovalCardProps) {
  // Key opt-in state by approval_id so changing card never exposes a 1-frame stale opt-in.
  const [optInById, setOptInById] = useState<
    Record<string, { remember: boolean; noteVaultRoot: string }>
  >({});
  const currentOptIn = optInById[card.approval_id] ?? { remember: false, noteVaultRoot: "" };
  const rememberForSession = currentOptIn.remember;
  const noteVaultRoot = currentOptIn.noteVaultRoot;

  const updateCurrentOptIn = (patch: Partial<{ remember: boolean; noteVaultRoot: string }>) => {
    setOptInById((prev) => {
      const existing = prev[card.approval_id] ?? { remember: false, noteVaultRoot: "" };
      return {
        ...prev,
        [card.approval_id]: { ...existing, ...patch },
      };
    });
  };

  const digestValid = HEX_SHA256_RE.test(card.payload_digest.trim());
  const connectorLabel = CONNECTOR_LABELS[card.connector_id] ?? card.connector_id;
  const eligibleForSessionGrant = isLowRiskGrantEligible(card);
  const requiresNoteVaultRoot =
    eligibleForSessionGrant
    && rememberForSession
    && card.action_kind === LowRiskActionKind.BoundedLocalNoteAppend;
  const trimmedVaultRoot = noteVaultRoot.trim();
  const missingRequiredVaultRoot = requiresNoteVaultRoot && trimmedVaultRoot.length === 0;
  const approveDisabled =
    busy || mobileLocked || resolved || !digestValid || missingRequiredVaultRoot;
  const discardDisabled = busy || mobileLocked || resolved;
  const approveLabel = card.risk_tier === WriteRiskTier.LowRiskReversible ? "Approve" : "Approve & Send";

  const handleApproveClick = () => {
    if (eligibleForSessionGrant && rememberForSession) {
      const options: ActionApprovalDecisionOptions = {
        activateSessionGrant: true,
        allowedActions: [card.action_kind as LowRiskActionKind],
        ...(requiresNoteVaultRoot && trimmedVaultRoot ? { noteVaultRoot: trimmedVaultRoot } : {}),
      };
      onApprove(card, options);
      return;
    }
    onApprove(card);
  };

  return (
    <PixelFrame
      variant={card.risk_tier === WriteRiskTier.LowRiskReversible ? FrameVariant.Primary : FrameVariant.Alert}
      className="px-card px-action-approval-card"
      data-testid="action-approval-card"
      data-card-id={card.card_id}
      data-approval-id={card.approval_id}
    >
      <header className="px-row-between">
        <div className="px-row-gap">
          <PixelIcon name={PixelIconName.Shield} />
          <strong>{connectorLabel}</strong>
          <span className="px-muted">{card.action_kind}</span>
        </div>
        <div className="px-row-gap">
          <span data-testid="action-approval-risk-badge">
            <PixelBadge tone={riskBadgeTone(card.risk_tier)}>
              {riskTierLabel(card.risk_tier)}
            </PixelBadge>
          </span>
          <span data-testid="action-approval-scope-badge">
            <PixelBadge tone={BadgeTone.Working}>
              {grantScopeLabel(card.grant_scope)}
            </PixelBadge>
          </span>
        </div>
      </header>

      <dl className="px-action-approval-meta">
        <div>
          <dt className="px-label">Recipient</dt>
          <dd data-testid="action-approval-recipient">{card.recipient_summary}</dd>
        </div>
        <div>
          <dt className="px-label">Target</dt>
          <dd data-testid="action-approval-target">{card.subject_or_target}</dd>
        </div>
      </dl>

      <div className="px-action-approval-preview-wrap">
        <div className="px-label">Exact Payload Preview</div>
        <pre
          className="px-action-approval-preview"
          data-testid="action-approval-payload-preview"
          style={{
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            margin: "0.25rem 0",
            padding: "0.5rem",
            maxHeight: "14rem",
            overflowY: "auto",
          }}
        >
          {card.payload_preview}
        </pre>
      </div>

      <div className="px-row-between px-muted" style={{ fontSize: "0.8rem" }}>
        <span
          data-testid="action-approval-digest"
          data-payload-digest={card.payload_digest}
          title={card.payload_digest}
        >
          SHA-256: <code>{formatTruncatedDigest(card.payload_digest)}</code>
        </span>
        <span>
          {card.readback_supported ? "Readback verified" : "No readback"} ·{" "}
          {card.reversible ? "Reversible" : "Irreversible once sent"}
        </span>
      </div>

      {!digestValid ? (
        <div className="px-muted" role="alert" data-testid="action-approval-digest-error">
          Payload digest is missing or invalid; approval is locked fail-closed.
        </div>
      ) : null}

      {mobileLocked ? (
        <div className="px-muted" data-testid="action-approval-mobile-locked">
          External write approvals require the operator desktop/web cockpit.
        </div>
      ) : null}

      {errorMessage ? (
        <div className="px-muted" role="alert" style={{ color: "var(--px-bad)" }}>
          {errorMessage}
        </div>
      ) : null}

      {eligibleForSessionGrant && !mobileLocked && !resolved ? (
        <SessionLowRiskOptIn
          approvalId={card.approval_id}
          actionKind={card.action_kind}
          busy={busy}
          rememberForSession={rememberForSession}
          noteVaultRoot={noteVaultRoot}
          onToggleRemember={(checked) => updateCurrentOptIn({ remember: checked })}
          onChangeNoteVaultRoot={(value) => updateCurrentOptIn({ noteVaultRoot: value })}
        />
      ) : null}

      <div className="px-row-gap">
        <PixelButton
          variant={ButtonVariant.Primary}
          disabled={approveDisabled}
          onClick={handleApproveClick}
        >
          <PixelIcon name={PixelIconName.Check} />
          <span>{busy ? "Approving..." : approveLabel}</span>
        </PixelButton>
        <PixelButton
          variant={ButtonVariant.Danger}
          disabled={discardDisabled}
          onClick={() => onDiscard(card)}
        >
          <PixelIcon name={PixelIconName.Close} />
          <span>Discard</span>
        </PixelButton>
      </div>
    </PixelFrame>
  );
}
