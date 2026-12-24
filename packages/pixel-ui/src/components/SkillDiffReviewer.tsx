import { useCallback, useEffect, useRef, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  JudgmentRuleAction,
  JudgmentRuleStatus,
  PixelIconName,
  SkillDraftStatus,
  type JudgmentRuleDraftItem,
  type SkillDraftItem,
} from "../types";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface SkillDiffReviewerProps {
  bridge: SeraphHostBridge;
  mobileLocked?: boolean;
  onSkillActivated?: () => Promise<void> | void;
}

function skillStatusTone(status: string): BadgeTone {
  switch (status) {
    case SkillDraftStatus.Activated:
      return BadgeTone.Ready;
    case SkillDraftStatus.Rejected:
      return BadgeTone.Off;
    default:
      return BadgeTone.NeedsYou;
  }
}

function ruleStatusTone(status: string): BadgeTone {
  switch (status) {
    case JudgmentRuleStatus.Accepted:
      return BadgeTone.Ready;
    case JudgmentRuleStatus.Rejected:
    case JudgmentRuleStatus.Reverted:
      return BadgeTone.Off;
    default:
      return BadgeTone.NeedsYou;
  }
}

function diffLineStyle(line: string): { color?: string; fontWeight?: number } {
  if (line.startsWith("+++") || line.startsWith("---")) {
    return { fontWeight: 700 };
  }
  if (line.startsWith("@@")) {
    return { color: "var(--px-accent, #7dd3fc)", fontWeight: 600 };
  }
  if (line.startsWith("+")) {
    return { color: "var(--px-good)" };
  }
  if (line.startsWith("-")) {
    return { color: "var(--px-bad)" };
  }
  return {};
}

async function isOwnershipProofRequired(resp: Response): Promise<boolean> {
  if (resp.status !== 403) return false;
  try {
    const body = (await resp.json()) as unknown;
    if (!body || typeof body !== "object") return false;
    const record = body as { code?: unknown; detail?: unknown };
    if (record.code === "ownership_proof_required") return true;
    if (
      record.detail
      && typeof record.detail === "object"
      && (record.detail as { code?: unknown }).code === "ownership_proof_required"
    ) {
      return true;
    }
  } catch {
    // Ignore non-JSON error bodies.
  }
  return false;
}

export function SkillDiffReviewer({
  bridge,
  mobileLocked = true,
  onSkillActivated,
}: SkillDiffReviewerProps) {
  const [skillDrafts, setSkillDrafts] = useState<SkillDraftItem[]>([]);
  const [ruleDrafts, setRuleDrafts] = useState<JudgmentRuleDraftItem[]>([]);
  const [editingSkillId, setEditingSkillId] = useState<string | null>(null);
  const [editedSkillContent, setEditedSkillContent] = useState("");
  const [editingRuleId, setEditingRuleId] = useState<string | null>(null);
  const [editedRuleText, setEditedRuleText] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);
  const [scanningRules, setScanningRules] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const seqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      seqRef.current += 1;
    };
  }, []);

  const loadDrafts = useCallback(async () => {
    if (mobileLocked) return;
    const seq = ++seqRef.current;
    setErrorMessage(null);
    const [skillsRes, rulesRes] = await Promise.allSettled([
      bridge.apiFetch("/api/skills/drafts", { cache: "no-store" }),
      bridge.apiFetch("/api/memory/dreaming/judgment-rules", { cache: "no-store" }),
    ]);
    if (!mountedRef.current || seqRef.current !== seq) return;

    const errors: string[] = [];

    if (skillsRes.status === "fulfilled" && skillsRes.value.ok) {
      const data = (await skillsRes.value.json().catch(() => ({}))) as { drafts?: SkillDraftItem[] };
      if (!mountedRef.current || seqRef.current !== seq) return;
      setSkillDrafts(Array.isArray(data.drafts) ? data.drafts : []);
    } else if (skillsRes.status === "fulfilled") {
      if (skillsRes.value.status === 401 || skillsRes.value.status === 403) {
        setSkillDrafts([]);
        const ownershipRequired = await isOwnershipProofRequired(skillsRes.value);
        if (!mountedRef.current || seqRef.current !== seq) return;
        errors.push(
          ownershipRequired
            ? "Account ownership setup required (Settings -> Security)."
            : `Operator sign-in required for SKILL.md drafts (HTTP ${skillsRes.value.status}).`,
        );
      } else if (skillsRes.value.status !== 404 && skillsRes.value.status >= 400) {
        errors.push(`Could not load pending SKILL.md drafts (HTTP ${skillsRes.value.status}).`);
      }
    } else {
      errors.push("Could not load pending SKILL.md drafts.");
    }

    if (rulesRes.status === "fulfilled" && rulesRes.value.ok) {
      const data = (await rulesRes.value.json().catch(() => ({}))) as {
        drafts?: JudgmentRuleDraftItem[];
      };
      if (!mountedRef.current || seqRef.current !== seq) return;
      setRuleDrafts(Array.isArray(data.drafts) ? data.drafts : []);
    } else if (rulesRes.status === "fulfilled") {
      if (rulesRes.value.status === 401 || rulesRes.value.status === 403) {
        setRuleDrafts([]);
        const ownershipRequired = await isOwnershipProofRequired(rulesRes.value);
        if (!mountedRef.current || seqRef.current !== seq) return;
        errors.push(
          ownershipRequired
            ? "Account ownership setup required (Settings -> Security)."
            : `Operator sign-in required for drafted judgment rules (HTTP ${rulesRes.value.status}).`,
        );
      } else if (rulesRes.value.status !== 404 && rulesRes.value.status >= 400) {
        errors.push(`Could not load drafted judgment rules (HTTP ${rulesRes.value.status}).`);
      }
    } else {
      errors.push("Could not load drafted judgment rules.");
    }

    if (mountedRef.current && seqRef.current === seq) {
      const uniqueErrors = Array.from(new Set(errors));
      setErrorMessage(uniqueErrors.length > 0 ? uniqueErrors.join(" ") : null);
    }
  }, [bridge, mobileLocked]);

  useEffect(() => {
    void loadDrafts();
  }, [loadDrafts]);

  const handleActivateSkill = async (draft: SkillDraftItem) => {
    setBusyId(draft.draft_id);
    setStatusMessage(null);
    setErrorMessage(null);
    try {
      const isEdited = editingSkillId === draft.draft_id;
      const bodyPayload: Record<string, unknown> = {
        expected_revision: draft.revision,
      };
      if (isEdited) {
        bodyPayload.edited_content = editedSkillContent;
      }
      const resp = await bridge.apiFetch(
        `/api/skills/drafts/${encodeURIComponent(draft.draft_id)}/activate`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(bodyPayload),
        },
      );
      if (!mountedRef.current) return;
      if (!resp.ok) {
        const errBody = (await resp.json().catch(() => ({}))) as {
          detail?: { message?: string; code?: string } | string;
        };
        if (!mountedRef.current) return;
        const msg =
          typeof errBody.detail === "object"
            ? errBody.detail?.message || errBody.detail?.code || `Activation failed (HTTP ${resp.status}).`
            : typeof errBody.detail === "string"
              ? errBody.detail
              : `Activation failed (HTTP ${resp.status}).`;
        setErrorMessage(msg);
        return;
      }
      setEditingSkillId(null);
      setEditedSkillContent("");
      setStatusMessage(`Activated skill '${draft.skill_name}'.`);
      await loadDrafts();
      if (!mountedRef.current) return;
      await onSkillActivated?.();
    } catch {
      if (mountedRef.current) {
        setErrorMessage("Could not activate SKILL.md draft.");
      }
    } finally {
      if (mountedRef.current) {
        setBusyId(null);
      }
    }
  };

  const handleRejectSkill = async (draft: SkillDraftItem) => {
    setBusyId(draft.draft_id);
    setStatusMessage(null);
    setErrorMessage(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/skills/drafts/${encodeURIComponent(draft.draft_id)}/reject`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ expected_revision: draft.revision }),
        },
      );
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setErrorMessage(`Could not reject skill draft (HTTP ${resp.status}).`);
        return;
      }
      setEditingSkillId(null);
      setStatusMessage(`Rejected skill draft '${draft.skill_name}'.`);
      await loadDrafts();
    } catch {
      if (mountedRef.current) {
        setErrorMessage("Could not reject SKILL.md draft.");
      }
    } finally {
      if (mountedRef.current) {
        setBusyId(null);
      }
    }
  };

  const handleScanJudgmentRules = async () => {
    setScanningRules(true);
    setStatusMessage(null);
    setErrorMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/memory/dreaming/judgment-rules/draft", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setErrorMessage(`Judgment rule sweep failed (HTTP ${resp.status}).`);
        return;
      }
      const data = (await resp.json().catch(() => ({}))) as { count?: number };
      if (!mountedRef.current) return;
      setStatusMessage(
        data.count && data.count > 0
          ? `Drafted ${data.count} judgment rule(s) for review.`
          : "No new repeated rejections met the judgment-rule threshold.",
      );
      await loadDrafts();
    } catch {
      if (mountedRef.current) {
        setErrorMessage("Could not scan rejections for judgment rules.");
      }
    } finally {
      if (mountedRef.current) {
        setScanningRules(false);
      }
    }
  };

  const handleRuleTransition = async (
    rule: JudgmentRuleDraftItem,
    action: JudgmentRuleAction,
    editedText?: string,
  ) => {
    setBusyId(rule.draft_id);
    setStatusMessage(null);
    setErrorMessage(null);
    try {
      const payload: Record<string, unknown> = {
        action,
        expected_revision: rule.revision,
        expected_preview_digest: rule.preview_digest,
      };
      if (action === JudgmentRuleAction.EditAndAccept) {
        payload.edited_rule_text = editedText ?? "";
      }
      const resp = await bridge.apiFetch(
        `/api/memory/dreaming/judgment-rules/${encodeURIComponent(rule.draft_id)}/transition`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
      );
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setErrorMessage(`Judgment rule action '${action}' failed (HTTP ${resp.status}).`);
        return;
      }
      setEditingRuleId(null);
      setEditedRuleText("");
      setStatusMessage(`Judgment rule updated (${action}).`);
      await loadDrafts();
    } catch {
      if (mountedRef.current) {
        setErrorMessage("Could not update judgment rule draft.");
      }
    } finally {
      if (mountedRef.current) {
        setBusyId(null);
      }
    }
  };

  if (mobileLocked) {
    return null;
  }

  return (
    <div className="px-sidebar-stack" data-testid="skill-diff-reviewer">
      <PixelFrame variant={FrameVariant.Gold} className="px-card">
        <div className="px-row-between">
          <h3 className="px-title">Reviewed SKILL.md Drafts ({skillDrafts.length})</h3>
          <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadDrafts()}>
            <PixelIcon name={PixelIconName.Refresh} />
            <span>Refresh</span>
          </PixelButton>
        </div>
        {errorMessage ? (
          <div className="px-muted" role="alert">
            {errorMessage}
          </div>
        ) : null}
        {statusMessage ? (
          <div className="px-muted" role="status">
            {statusMessage}
          </div>
        ) : null}
        {skillDrafts.length === 0 ? (
          <div className="px-muted">
            No pending trace-derived SKILL.md drafts waiting for review.
          </div>
        ) : (
          <ul className="px-list">
            {skillDrafts.map((draft) => {
              const isPending = draft.status === SkillDraftStatus.PendingReview;
              const isEditing = editingSkillId === draft.draft_id;
              const busy = busyId === draft.draft_id;
              const diffLines = draft.unified_diff ? draft.unified_diff.split("\n") : [];
              return (
                <li
                  key={draft.draft_id}
                  className="px-list-item"
                  data-testid={`skill-draft-${draft.draft_id}`}
                >
                  <div className="px-row-between">
                    <strong>
                      {draft.skill_name} ({draft.file_name})
                    </strong>
                    <div className="px-row-gap">
                      <PixelBadge tone={BadgeTone.Off}>
                        trace: {draft.provenance_trace_id}
                      </PixelBadge>
                      <PixelBadge tone={skillStatusTone(draft.status)}>{draft.status}</PixelBadge>
                    </div>
                  </div>
                  <div className="px-muted">{draft.description}</div>
                  <div className="px-row-gap" data-testid={`skill-draft-perms-${draft.draft_id}`}>
                    <span className="px-label">Permissions:</span>
                    {(() => {
                      const elevatedSet = new Set(draft.elevated_permissions ?? []);
                      const allPerms = Array.from(
                        new Set([...draft.declared_permissions, ...(draft.elevated_permissions ?? [])]),
                      );
                      if (allPerms.length === 0) {
                        return <PixelBadge tone={BadgeTone.Ready}>read-only / none</PixelBadge>;
                      }
                      return allPerms.map((perm) =>
                        elevatedSet.has(perm) ? (
                          <PixelBadge
                            key={perm}
                            tone={BadgeTone.Blocked}
                            data-testid={`skill-draft-elevated-perm-${draft.draft_id}-${perm}`}
                          >
                            Elevated: {perm}
                          </PixelBadge>
                        ) : (
                          <PixelBadge key={perm} tone={BadgeTone.NeedsYou}>
                            {perm}
                          </PixelBadge>
                        ),
                      );
                    })()}
                  </div>
                  {diffLines.length > 0 ? (
                    <pre
                      className="px-msg-body"
                      data-testid={`skill-draft-diff-${draft.draft_id}`}
                      style={{ overflowX: "auto", whiteSpace: "pre" }}
                    >
                      {diffLines.map((line, index) => (
                        <div key={`${draft.draft_id}-diff-${index}`} style={diffLineStyle(line)}>
                          {line}
                        </div>
                      ))}
                    </pre>
                  ) : null}
                  {isEditing ? (
                    <label className="px-form-row">
                      <span className="px-label">Edit SKILL.md Draft</span>
                      <textarea
                        className="px-textarea"
                        rows={8}
                        aria-label="Edit SKILL.md draft"
                        value={editedSkillContent}
                        onChange={(e) => setEditedSkillContent(e.target.value)}
                      />
                    </label>
                  ) : null}
                  {isPending ? (
                    <div className="px-row-gap">
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={busy}
                        onClick={() => void handleActivateSkill(draft)}
                      >
                        <PixelIcon name={PixelIconName.Check} />
                        <span>{isEditing ? "Save & Accept" : "Accept"}</span>
                      </PixelButton>
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={busy}
                        onClick={() => {
                          if (isEditing) {
                            setEditingSkillId(null);
                            setEditedSkillContent("");
                          } else {
                            setEditingSkillId(draft.draft_id);
                            setEditedSkillContent(draft.draft_content);
                          }
                        }}
                      >
                        <span>{isEditing ? "Cancel Edit" : "Edit"}</span>
                      </PixelButton>
                      <PixelButton
                        variant={ButtonVariant.Danger}
                        disabled={busy}
                        onClick={() => void handleRejectSkill(draft)}
                      >
                        <PixelIcon name={PixelIconName.Close} />
                        <span>Reject</span>
                      </PixelButton>
                    </div>
                  ) : null}
                </li>
              );
            })}
          </ul>
        )}
      </PixelFrame>

      <PixelFrame className="px-card" data-testid="judgment-rule-reviewer">
        <div className="px-row-between">
          <h3 className="px-title">Nightly Judgment Rule Drafts ({ruleDrafts.length})</h3>
          <PixelButton
            variant={ButtonVariant.Secondary}
            disabled={scanningRules}
            onClick={() => void handleScanJudgmentRules()}
          >
            <PixelIcon name={PixelIconName.Refresh} />
            <span>{scanningRules ? "Scanning..." : "Scan Rejections"}</span>
          </PixelButton>
        </div>
        {ruleDrafts.length === 0 ? (
          <div className="px-muted">
            No drafted judgment rules yet. Repeated operator rejections or explicit corrections appear here for review.
          </div>
        ) : (
          <ul className="px-list">
            {ruleDrafts.map((rule) => {
              const isPending = rule.status === JudgmentRuleStatus.PendingReview;
              const isAccepted = rule.status === JudgmentRuleStatus.Accepted;
              const isEditing = editingRuleId === rule.draft_id;
              const busy = busyId === rule.draft_id;
              return (
                <li
                  key={rule.draft_id}
                  className="px-list-item"
                  data-testid={`judgment-rule-${rule.draft_id}`}
                >
                  <div className="px-row-between">
                    <span className="px-label">
                      {rule.scope} · {rule.clue_kind}
                    </span>
                    <PixelBadge tone={ruleStatusTone(rule.status)}>{rule.status}</PixelBadge>
                  </div>
                  <div>{rule.accepted_rule_text || rule.proposed_rule_text}</div>
                  <div className="px-muted">
                    Evidence ({rule.clue_count}): {rule.evidence_ids.join(", ")}
                  </div>
                  {isEditing ? (
                    <div className="px-composer-row">
                      <input
                        type="text"
                        className="px-input"
                        aria-label="Edit judgment rule text"
                        value={editedRuleText}
                        onChange={(e) => setEditedRuleText(e.target.value)}
                      />
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={busy || !editedRuleText.trim()}
                        onClick={() =>
                          void handleRuleTransition(
                            rule,
                            JudgmentRuleAction.EditAndAccept,
                            editedRuleText.trim(),
                          )
                        }
                      >
                        <span>Save &amp; Accept</span>
                      </PixelButton>
                      <PixelButton
                        variant={ButtonVariant.Ghost}
                        onClick={() => {
                          setEditingRuleId(null);
                          setEditedRuleText("");
                        }}
                      >
                        <span>Cancel</span>
                      </PixelButton>
                    </div>
                  ) : null}
                  {isPending && !isEditing ? (
                    <div className="px-row-gap">
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={busy}
                        onClick={() => void handleRuleTransition(rule, JudgmentRuleAction.Accept)}
                      >
                        <PixelIcon name={PixelIconName.Check} />
                        <span>Accept</span>
                      </PixelButton>
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={busy}
                        onClick={() => {
                          setEditingRuleId(rule.draft_id);
                          setEditedRuleText(rule.proposed_rule_text);
                        }}
                      >
                        <span>Edit</span>
                      </PixelButton>
                      <PixelButton
                        variant={ButtonVariant.Danger}
                        disabled={busy}
                        onClick={() => void handleRuleTransition(rule, JudgmentRuleAction.Reject)}
                      >
                        <PixelIcon name={PixelIconName.Close} />
                        <span>Reject</span>
                      </PixelButton>
                    </div>
                  ) : null}
                  {isAccepted ? (
                    <div className="px-row-gap">
                      <PixelButton
                        variant={ButtonVariant.Danger}
                        disabled={busy}
                        onClick={() => void handleRuleTransition(rule, JudgmentRuleAction.Revert)}
                      >
                        <span>Revert Rule</span>
                      </PixelButton>
                    </div>
                  ) : null}
                </li>
              );
            })}
          </ul>
        )}
      </PixelFrame>
    </div>
  );
}
