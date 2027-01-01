import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  type SettingsSection,
} from "../types";
import { humanizeError } from "../lib/humanErrors";
import { type SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";
import { ProactiveReadinessCard } from "./ProactiveReadinessCard";

export enum DossierActionCardRiskTier {
  SessionLowRisk = "session_low_risk",
  ExactDigestApproval = "exact_digest_approval",
}

export enum DossierActionCardKind {
  LocalUnsentDraft = "local_unsent_draft",
  BoundedNoteAppend = "bounded_note_append",
  ExternalWriteApproval = "external_write_approval",
}

export enum MarkdownBlockKind {
  Heading1 = "heading1",
  Heading2 = "heading2",
  Heading3 = "heading3",
  Bullet = "bullet",
  Paragraph = "paragraph",
}

export interface SafeMarkdownBlock {
  kind: MarkdownBlockKind;
  text: string;
}

export interface SignalBlueprintInputSlot {
  name: string;
  input_type: string;
  description?: string;
  required?: boolean;
  default?: unknown;
}

export interface SignalBlueprintTemplate {
  template_id: string;
  version: string;
  name: string;
  description: string;
  signal_adapter: string;
  delivery_policy: string;
  input_slots: SignalBlueprintInputSlot[];
}

export interface SignalBlueprintInstance {
  instance_id: string;
  template_id: string;
  template_version: string;
  name: string;
  enabled: boolean;
  input_values: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface DossierActionCardItem {
  card_id: string;
  kind: DossierActionCardKind | string;
  risk_tier: DossierActionCardRiskTier | string;
  title: string;
  summary: string;
  delivery_policy: string;
  requires_exact_digest_approval: boolean;
  source_ref: string;
}

export interface DossierSectionItem {
  section_id: string;
  title: string;
  source_kind: string;
  items: Array<Record<string, unknown>>;
  synthesis?: string | null;
}

export interface DailyResearchDossierItem {
  dossier_id: string;
  dossier_date: string;
  title: string;
  generated_at: string;
  push_summary: string;
  sections: DossierSectionItem[];
  action_cards: DossierActionCardItem[];
  blueprint_receipt_count: number;
  inbox_capture_count: number;
  changed_signal_count: number;
  synthesizer_invoked: boolean;
}

export interface TelegramDossierReceipt {
  status: string;
  dossier_date: string;
  dossier_id: string;
  idempotency_key: string;
  reason?: string | null;
  external_message_id?: string | null;
}

export enum ResearchSourceStatus {
  Collected = "collected",
  Empty = "empty",
  Unconfigured = "unconfigured",
  Degraded = "degraded",
  Blocked = "blocked",
}

export interface SourceCollectionReceiptItem {
  instance_id: string;
  template_id: string;
  adapter_kind: string;
  source_id: string;
  status: ResearchSourceStatus;
  item_count: number;
  detail: string;
  collected_at: string;
}

const VALID_RESEARCH_SOURCE_STATUSES = new Set<string>(Object.values(ResearchSourceStatus));

function parseSourceCollectionReceipts(raw: unknown): SourceCollectionReceiptItem[] {
  if (!Array.isArray(raw)) return [];
  const receipts: SourceCollectionReceiptItem[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== "object") continue;
    const obj = entry as Record<string, unknown>;
    if (
      typeof obj.instance_id !== "string"
      || typeof obj.template_id !== "string"
      || typeof obj.adapter_kind !== "string"
      || typeof obj.source_id !== "string"
      || typeof obj.status !== "string"
      || !VALID_RESEARCH_SOURCE_STATUSES.has(obj.status)
      || typeof obj.item_count !== "number"
      || !Number.isFinite(obj.item_count)
      || typeof obj.detail !== "string"
      || typeof obj.collected_at !== "string"
    ) {
      continue;
    }
    receipts.push({
      instance_id: obj.instance_id,
      template_id: obj.template_id,
      adapter_kind: obj.adapter_kind,
      source_id: obj.source_id,
      status: obj.status as ResearchSourceStatus,
      item_count: Math.max(0, Math.floor(obj.item_count)),
      detail: obj.detail,
      collected_at: obj.collected_at,
    });
  }
  return receipts;
}

function sourceStatusBadgeTone(status: ResearchSourceStatus | string): BadgeTone {
  switch (status) {
    case ResearchSourceStatus.Collected:
      return BadgeTone.Ready;
    case ResearchSourceStatus.Blocked:
      return BadgeTone.Blocked;
    case ResearchSourceStatus.Degraded:
      return BadgeTone.NeedsYou;
    case ResearchSourceStatus.Empty:
    case ResearchSourceStatus.Unconfigured:
    default:
      return BadgeTone.Off;
  }
}

export interface ResearchRoutinesPanelProps {
  bridge: SeraphHostBridge;
  onOpenSettings?: (section: SettingsSection, focusTarget?: string) => void;
}

async function readApiError(resp: Response, fallback: string): Promise<string> {
  let detail = "";
  try {
    const body = (await resp.json()) as { detail?: unknown; message?: unknown };
    if (typeof body.detail === "string" && body.detail.trim()) {
      detail = body.detail.trim();
    } else if (body.detail && typeof body.detail === "object") {
      const obj = body.detail as { code?: unknown; message?: unknown };
      const msg = typeof obj.message === "string" ? obj.message.trim() : "";
      const code = typeof obj.code === "string" ? obj.code.trim() : "";
      if (msg && code) detail = `${msg} (${code})`;
      else if (msg) detail = msg;
      else if (code) detail = `${fallback} (${code})`;
    } else if (typeof body.message === "string" && body.message.trim()) {
      detail = body.message.trim();
    }
  } catch {
    // Ignore non-JSON error bodies.
  }
  return humanizeError(detail || fallback, resp.status).summary;
}

function slugifyInstanceId(raw: string): string {
  const cleaned = raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^[^a-z0-9]+/, "")
    .replace(/-+$/, "");
  return cleaned.slice(0, 64) || `research-${Date.now().toString(36)}`;
}

/**
 * Pure, safe Markdown line parser that emits plain text blocks.
 * Never produces raw HTML and never uses dangerouslySetInnerHTML.
 */
export function parseSafeMarkdownBlocks(markdown: string): SafeMarkdownBlock[] {
  const blocks: SafeMarkdownBlock[] = [];
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) continue;
    if (line.startsWith("### ")) {
      blocks.push({ kind: MarkdownBlockKind.Heading3, text: line.slice(4).trim() });
    } else if (line.startsWith("## ")) {
      blocks.push({ kind: MarkdownBlockKind.Heading2, text: line.slice(3).trim() });
    } else if (line.startsWith("# ")) {
      blocks.push({ kind: MarkdownBlockKind.Heading1, text: line.slice(2).trim() });
    } else if (line.startsWith("- ") || line.startsWith("* ")) {
      blocks.push({ kind: MarkdownBlockKind.Bullet, text: line.slice(2).trim() });
    } else {
      blocks.push({ kind: MarkdownBlockKind.Paragraph, text: line });
    }
  }
  return blocks;
}

/**
 * Pure, safe inline Markdown renderer for **bold** and `code` spans.
 * Emits React elements only; never produces raw HTML or uses dangerouslySetInnerHTML.
 */
export function renderSafeInlineMarkdown(text: string): ReactNode {
  if (!text.includes("**") && !text.includes("`")) {
    return text;
  }
  const nodes: ReactNode[] = [];
  const tokenRegex = /(\*\*([^*\n]+?)\*\*|`([^`\n]+?)`)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;
  while ((match = tokenRegex.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    if (match[2] !== undefined) {
      nodes.push(<strong key={`b-${key++}`}>{match[2]}</strong>);
    } else if (match[3] !== undefined) {
      nodes.push(<code key={`c-${key++}`} className="px-md-code">{match[3]}</code>);
    }
    lastIndex = tokenRegex.lastIndex;
  }
  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes.length > 0 ? nodes : text;
}

function buildFallbackDossierMarkdown(dossier: DailyResearchDossierItem): string {
  const lines: string[] = [
    `# ${dossier.title}`,
    `- Date: ${dossier.dossier_date}`,
    `- Changed Signals: ${dossier.changed_signal_count}`,
    `- Blueprint Receipts: ${dossier.blueprint_receipt_count}`,
    `- Inbox Captures: ${dossier.inbox_capture_count}`,
    "## Push Summary",
    dossier.push_summary,
  ];
  if (dossier.sections.length > 0) {
    lines.push("## Sections");
    for (const sec of dossier.sections) {
      lines.push(`### ${sec.title} (${sec.source_kind})`);
      if (sec.synthesis) lines.push(sec.synthesis);
      for (const item of sec.items) {
        const label = String(item.title ?? item.id ?? item.capture_id ?? "Item");
        const url = typeof item.url === "string" && item.url.trim() ? ` — ${item.url.trim()}` : "";
        lines.push(`- ${label}${url}`);
      }
    }
  }
  return lines.join("\n");
}

function isCardSessionLowRiskEligible(card: DossierActionCardItem): boolean {
  const requiresExactApproval =
    card.requires_exact_digest_approval
    || card.risk_tier === DossierActionCardRiskTier.ExactDigestApproval;
  if (requiresExactApproval) return false;
  return (
    card.risk_tier === DossierActionCardRiskTier.SessionLowRisk
    && (
      card.kind === DossierActionCardKind.LocalUnsentDraft
      || card.kind === DossierActionCardKind.BoundedNoteAppend
    )
  );
}

function riskTierBadgeTone(card: DossierActionCardItem): BadgeTone {
  return isCardSessionLowRiskEligible(card) ? BadgeTone.Ready : BadgeTone.NeedsYou;
}

function riskTierLabel(card: DossierActionCardItem): string {
  return isCardSessionLowRiskEligible(card)
    ? "Local draft only"
    : "Needs your approval";
}

export function ResearchRoutinesPanel({ bridge, onOpenSettings }: ResearchRoutinesPanelProps) {
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [readinessRefreshToken, setReadinessRefreshToken] = useState(0);

  const [templates, setTemplates] = useState<SignalBlueprintTemplate[]>([]);
  const [instances, setInstances] = useState<SignalBlueprintInstance[]>([]);
  const [dossiers, setDossiers] = useState<DailyResearchDossierItem[]>([]);
  const [selectedDossierId, setSelectedDossierId] = useState<string | null>(null);
  const [markdownByDossierId, setMarkdownByDossierId] = useState<Record<string, string>>({});
  const [markdownErrorByDossierId, setMarkdownErrorByDossierId] = useState<Record<string, string | null>>({});
  const [savedDraftByCardId, setSavedDraftByCardId] = useState<Record<string, string>>({});
  const [sourceReceipts, setSourceReceipts] = useState<SourceCollectionReceiptItem[]>([]);

  // Create-instance form state
  const [selectedTemplateId, setSelectedTemplateId] = useState<string>("");
  const [newInstanceName, setNewInstanceName] = useState<string>("");
  const [slotValues, setSlotValues] = useState<Record<string, string>>({});

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const loadAbortRef = useRef<AbortController | null>(null);
  const runDossierAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
      loadAbortRef.current?.abort();
      runDossierAbortRef.current?.abort();
    };
  }, []);

  const selectedTemplate = useMemo(
    () => templates.find((tpl) => tpl.template_id === selectedTemplateId) ?? null,
    [templates, selectedTemplateId],
  );

  const selectedDossier = useMemo(() => {
    if (dossiers.length === 0) return null;
    if (selectedDossierId) {
      return dossiers.find((d) => d.dossier_id === selectedDossierId) ?? dossiers[0];
    }
    return dossiers[0];
  }, [dossiers, selectedDossierId]);

  const loadAll = useCallback(async () => {
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;
    const seq = ++loadSeqRef.current;
    const isCurrent = () => mountedRef.current && seq === loadSeqRef.current && !controller.signal.aborted;
    setLoading(true);
    try {
      const [tplRes, instRes, dosRes] = await Promise.allSettled([
        bridge.apiFetch("/api/signals/blueprints/templates", { cache: "no-store", signal: controller.signal }),
        bridge.apiFetch("/api/signals/blueprints", { cache: "no-store", signal: controller.signal }),
        bridge.apiFetch("/api/signals/dossiers", { cache: "no-store", signal: controller.signal }),
      ]);
      if (!isCurrent()) return;

      const errors: string[] = [];

      if (tplRes.status === "fulfilled" && tplRes.value.ok) {
        try {
          const data = (await tplRes.value.json()) as { templates?: SignalBlueprintTemplate[] };
          const list = Array.isArray(data?.templates) ? data.templates : [];
          if (isCurrent()) {
            setTemplates(list);
            setSelectedTemplateId((prev) => (prev && list.some((t) => t.template_id === prev) ? prev : list[0]?.template_id ?? ""));
          }
        } catch {
          if (isCurrent()) setTemplates([]);
        }
      } else if (tplRes.status === "fulfilled" && tplRes.value.status !== 404) {
        errors.push(await readApiError(tplRes.value, "Failed to load blueprint templates"));
      }

      if (instRes.status === "fulfilled" && instRes.value.ok) {
        try {
          const data = (await instRes.value.json()) as { instances?: SignalBlueprintInstance[] };
          if (isCurrent()) {
            setInstances(Array.isArray(data?.instances) ? data.instances : []);
          }
        } catch {
          if (isCurrent()) setInstances([]);
        }
      } else if (instRes.status === "fulfilled" && instRes.value.status !== 404) {
        errors.push(await readApiError(instRes.value, "Failed to load blueprint instances"));
      }

      if (dosRes.status === "fulfilled" && dosRes.value.ok) {
        try {
          const data = (await dosRes.value.json()) as { dossiers?: DailyResearchDossierItem[] };
          const list = Array.isArray(data?.dossiers) ? data.dossiers : [];
          if (isCurrent()) {
            setDossiers(list);
            setSelectedDossierId((prev) => (prev && list.some((d) => d.dossier_id === prev) ? prev : list[0]?.dossier_id ?? null));
          }
        } catch {
          if (isCurrent()) setDossiers([]);
        }
      } else if (dosRes.status === "fulfilled" && dosRes.value.status !== 404) {
        errors.push(await readApiError(dosRes.value, "Failed to load research dossiers"));
      }

      if (isCurrent()) {
        setError(errors.length > 0 ? errors[0] : null);
      }
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [bridge]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  // Fetch markdown for selected dossier when not yet cached
  useEffect(() => {
    if (!selectedDossier) return;
    const dossierId = selectedDossier.dossier_id;
    if (markdownByDossierId[dossierId] !== undefined) return;
    const controller = new AbortController();
    void (async () => {
      try {
        const resp = await bridge.apiFetch(`/api/signals/dossiers/${encodeURIComponent(dossierId)}/markdown`, {
          cache: "no-store",
          signal: controller.signal,
        });
        if (controller.signal.aborted || !mountedRef.current) return;
        if (resp.ok) {
          const body = (await resp.json()) as { markdown?: string };
          if (typeof body?.markdown === "string" && body.markdown.trim()) {
            setMarkdownErrorByDossierId((prev) => ({ ...prev, [dossierId]: null }));
            setMarkdownByDossierId((prev) => ({ ...prev, [dossierId]: body.markdown as string }));
            return;
          }
          setMarkdownErrorByDossierId((prev) => ({
            ...prev,
            [dossierId]: "Dossier Markdown artifact was empty; showing structured summary.",
          }));
        } else {
          const msg = await readApiError(resp, "Failed to load dossier Markdown");
          if (!controller.signal.aborted && mountedRef.current) {
            setMarkdownErrorByDossierId((prev) => ({
              ...prev,
              [dossierId]: `${msg} — showing structured summary.`,
            }));
          }
        }
      } catch (err) {
        if (controller.signal.aborted || !mountedRef.current) return;
        const msg = humanizeError(err instanceof Error ? err.message : String(err)).summary;
        setMarkdownErrorByDossierId((prev) => ({
          ...prev,
          [dossierId]: `${msg} — showing structured summary.`,
        }));
      }
      if (!controller.signal.aborted && mountedRef.current) {
        setMarkdownByDossierId((prev) => ({
          ...prev,
          [dossierId]: buildFallbackDossierMarkdown(selectedDossier),
        }));
      }
    })();
    return () => {
      controller.abort();
    };
  }, [bridge, selectedDossier, markdownByDossierId]);

  const handleCreateInstance = useCallback(async () => {
    if (!selectedTemplate) return;
    const trimmedName = newInstanceName.trim() || selectedTemplate.name;
    const instanceId = slugifyInstanceId(trimmedName);

    const inputValues: Record<string, unknown> = {};
    for (const slot of selectedTemplate.input_slots) {
      const raw = (slotValues[slot.name] ?? "").trim();
      if (!raw) {
        if (slot.default !== undefined && slot.default !== null) {
          inputValues[slot.name] = slot.default;
        }
        continue;
      }
      if (slot.input_type === "string_list") {
        inputValues[slot.name] = raw
          .split(",")
          .map((part) => part.trim())
          .filter(Boolean);
      } else if (slot.input_type === "integer") {
        const parsed = Number.parseInt(raw, 10);
        if (!Number.isNaN(parsed)) inputValues[slot.name] = parsed;
      } else if (slot.input_type === "boolean") {
        inputValues[slot.name] = raw.toLowerCase() === "true";
      } else {
        inputValues[slot.name] = raw;
      }
    }

    setBusyKey("create-blueprint");
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch("/api/signals/blueprints", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          instance_id: instanceId,
          template_id: selectedTemplate.template_id,
          name: trimmedName,
          input_values: inputValues,
          enabled: true,
        }),
      });
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setError(await readApiError(resp, "Failed to create research blueprint"));
        return;
      }
      setNewInstanceName("");
      setSlotValues({});
      setNotice(`Created research blueprint "${trimmedName}".`);
      setReadinessRefreshToken((prev) => prev + 1);
      await loadAll();
    } catch (err) {
      if (mountedRef.current) {
        setError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
      }
    } finally {
      if (mountedRef.current) setBusyKey(null);
    }
  }, [bridge, loadAll, newInstanceName, selectedTemplate, slotValues]);

  const handleToggleInstance = useCallback(
    async (instance: SignalBlueprintInstance) => {
      const nextEnabled = !instance.enabled;
      setBusyKey(`toggle:${instance.instance_id}`);
      setError(null);
      setNotice(null);
      try {
        const resp = await bridge.apiFetch(`/api/signals/blueprints/${encodeURIComponent(instance.instance_id)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: nextEnabled }),
        });
        if (!mountedRef.current) return;
        if (!resp.ok) {
          setError(await readApiError(resp, "Failed to update research blueprint"));
          return;
        }
        setNotice(`${nextEnabled ? "Enabled" : "Paused"} blueprint "${instance.name}".`);
        setReadinessRefreshToken((prev) => prev + 1);
        await loadAll();
      } catch (err) {
        if (mountedRef.current) {
          setError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
        }
      } finally {
        if (mountedRef.current) setBusyKey(null);
      }
    },
    [bridge, loadAll],
  );

  const handleBuildDailyDossier = useCallback(async () => {
    runDossierAbortRef.current?.abort();
    const controller = new AbortController();
    runDossierAbortRef.current = controller;
    setBusyKey("run-daily-dossier");
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch("/api/signals/dossiers/run-daily", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ include_inbox_captures: true, notify_telegram: true }),
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!resp.ok) {
        setSourceReceipts([]);
        setError(await readApiError(resp, "Failed to build daily dossier"));
        return;
      }
      const data = (await resp.json()) as {
        dossier?: DailyResearchDossierItem;
        markdown?: string;
        telegram?: TelegramDossierReceipt;
        source_receipts?: unknown;
      };
      if (!mountedRef.current || controller.signal.aborted) return;
      setSourceReceipts(parseSourceCollectionReceipts(data?.source_receipts));
      if (data?.dossier) {
        const built = data.dossier;
        if (typeof data.markdown === "string") {
          setMarkdownErrorByDossierId((prev) => ({ ...prev, [built.dossier_id]: null }));
          setMarkdownByDossierId((prev) => ({ ...prev, [built.dossier_id]: data.markdown as string }));
        }
        setSelectedDossierId(built.dossier_id);
        const tgNote = data.telegram?.status ? ` (Telegram: ${data.telegram.status})` : "";
        setNotice(`Built daily dossier ${built.dossier_date}${tgNote}.`);
      }
      setReadinessRefreshToken((prev) => prev + 1);
      await loadAll();
    } catch (err) {
      if (controller.signal.aborted) return;
      if (mountedRef.current) {
        setSourceReceipts([]);
        setError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
      }
    } finally {
      if (runDossierAbortRef.current === controller) {
        runDossierAbortRef.current = null;
      }
      if (mountedRef.current) setBusyKey(null);
    }
  }, [bridge, loadAll]);

  const handleSaveLocalDraft = useCallback(
    async (card: DossierActionCardItem) => {
      setBusyKey(`draft:${card.card_id}`);
      setError(null);
      setNotice(null);
      try {
        const resp = await bridge.apiFetch("/api/drafts/local", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            target_channel: "note",
            recipient: "operator",
            subject: card.title,
            body: `${card.summary}\n\nSource: ${card.source_ref}`,
            draft_kind: "unsent_local_draft",
            auto_send: false,
            delivery_mode: "local_draft_only",
          }),
        });
        if (!mountedRef.current) return;
        if (!resp.ok) {
          setError(await readApiError(resp, "Failed to save local unsent draft"));
          return;
        }
        const record = (await resp.json()) as { draft_id?: string };
        const draftId = record?.draft_id || "saved";
        setSavedDraftByCardId((prev) => ({ ...prev, [card.card_id]: draftId }));
        setNotice(`Saved local unsent draft (${draftId}). Nothing was sent.`);
      } catch (err) {
        if (mountedRef.current) {
          setError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
        }
      } finally {
        if (mountedRef.current) setBusyKey(null);
      }
    },
    [bridge],
  );

  const selectedMarkdownError = selectedDossier
    ? markdownErrorByDossierId[selectedDossier.dossier_id] ?? null
    : null;

  const selectedMarkdown = selectedDossier
    ? markdownByDossierId[selectedDossier.dossier_id] ?? buildFallbackDossierMarkdown(selectedDossier)
    : "";

  const markdownBlocks = useMemo(
    () => (selectedMarkdown ? parseSafeMarkdownBlocks(selectedMarkdown) : []),
    [selectedMarkdown],
  );

  return (
    <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="research-routines-panel">
      <div className="px-row-between">
        <h3 className="px-title">Proactive Research &amp; Daily Dossiers</h3>
        <div className="px-row-gap">
          <PixelBadge tone={instances.length > 0 ? BadgeTone.Working : BadgeTone.Off}>
            {instances.length} blueprint{instances.length === 1 ? "" : "s"}
          </PixelBadge>
          <PixelButton
            variant={ButtonVariant.Primary}
            disabled={busyKey !== null || loading}
            onClick={() => void handleBuildDailyDossier()}
          >
            <PixelIcon name={PixelIconName.Spark} />
            <span>{busyKey === "run-daily-dossier" ? "Building…" : "Build Daily Dossier"}</span>
          </PixelButton>
        </div>
      </div>

      {notice ? (
        <div className="px-muted" data-testid="research-routines-notice">{notice}</div>
      ) : null}
      {error ? (
        <div className="px-muted" data-testid="research-routines-error">{error}</div>
      ) : null}

      {sourceReceipts.length > 0 ? (
        <div className="px-sidebar-stack" data-testid="research-source-receipts">
          <div className="px-row-between">
            <strong>Latest Source Collection Receipts</strong>
            <PixelBadge tone={BadgeTone.Off}>
              {sourceReceipts.length} source{sourceReceipts.length === 1 ? "" : "s"}
            </PixelBadge>
          </div>
          <ul className="px-list">
            {sourceReceipts.map((receipt) => (
              <li
                key={`${receipt.instance_id}:${receipt.source_id}`}
                className="px-list-item"
                data-testid={`source-receipt-${receipt.instance_id}`}
              >
                <div className="px-row-between">
                  <strong>{receipt.source_id}</strong>
                  <div className="px-row-gap">
                    <PixelBadge tone={sourceStatusBadgeTone(receipt.status)}>
                      {receipt.status}
                    </PixelBadge>
                    <PixelBadge tone={BadgeTone.Off}>
                      {receipt.item_count} item{receipt.item_count === 1 ? "" : "s"}
                    </PixelBadge>
                  </div>
                </div>
                <div className="px-muted">
                  {receipt.instance_id} · {receipt.adapter_kind}
                  {receipt.detail ? ` — ${receipt.detail}` : ""}
                </div>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <ProactiveReadinessCard
        bridge={bridge}
        onOpenSettings={onOpenSettings}
        onRunDossierNow={() => void handleBuildDailyDossier()}
        runningDossier={busyKey === "run-daily-dossier"}
        refreshToken={readinessRefreshToken}
      />

      {/* Create Blueprint Instance from Template */}
      {templates.length > 0 ? (
        <div className="px-sidebar-stack" data-testid="research-template-creator">
          <div className="px-row-between">
            <strong>New Research Blueprint</strong>
            <PixelBadge tone={BadgeTone.Off}>{templates.length} templates</PixelBadge>
          </div>
          <label className="px-form-row">
            <span className="px-label">Template</span>
            <select
              className="px-select"
              aria-label="Blueprint template"
              value={selectedTemplateId}
              onChange={(e) => {
                setSelectedTemplateId(e.target.value);
                setSlotValues({});
              }}
            >
              {templates.map((tpl) => (
                <option key={tpl.template_id} value={tpl.template_id}>
                  {tpl.name} ({tpl.signal_adapter})
                </option>
              ))}
            </select>
          </label>
          {selectedTemplate ? (
            <>
              <div className="px-muted">{selectedTemplate.description}</div>
              <label className="px-form-row">
                <span className="px-label">Instance Name</span>
                <input
                  className="px-input"
                  type="text"
                  aria-label="Blueprint instance name"
                  placeholder={selectedTemplate.name}
                  value={newInstanceName}
                  onChange={(e) => setNewInstanceName(e.target.value)}
                />
              </label>
              {selectedTemplate.input_slots
                .filter((slot) => slot.required)
                .map((slot) => (
                  <label key={slot.name} className="px-form-row">
                    <span className="px-label">{slot.name} (required)</span>
                    <input
                      className="px-input"
                      type="text"
                      aria-label={`Blueprint input ${slot.name}`}
                      placeholder={slot.description || slot.name}
                      value={slotValues[slot.name] ?? ""}
                      onChange={(e) =>
                        setSlotValues((prev) => ({ ...prev, [slot.name]: e.target.value }))
                      }
                    />
                  </label>
                ))}
              <div className="px-row-gap">
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  disabled={busyKey !== null}
                  onClick={() => void handleCreateInstance()}
                >
                  <PixelIcon name={PixelIconName.Plus} />
                  <span>{busyKey === "create-blueprint" ? "Creating…" : "Create Blueprint"}</span>
                </PixelButton>
              </div>
            </>
          ) : null}
        </div>
      ) : null}

      {/* Active Blueprint Instances */}
      <div className="px-sidebar-stack" data-testid="research-blueprint-instances">
        <strong>Configured Research Blueprints</strong>
        {instances.length === 0 ? (
          <div className="px-muted">No research blueprint instances configured yet.</div>
        ) : (
          <ul className="px-list">
            {instances.map((inst) => (
              <li
                key={inst.instance_id}
                className="px-list-item"
                data-testid={`blueprint-instance-${inst.instance_id}`}
              >
                <div className="px-row-between">
                  <strong>{inst.name}</strong>
                  <div className="px-row-gap">
                    <PixelBadge tone={inst.enabled ? BadgeTone.Ready : BadgeTone.Off}>
                      {inst.enabled ? "Enabled" : "Paused"}
                    </PixelBadge>
                    <PixelBadge tone={BadgeTone.Off}>v{inst.template_version}</PixelBadge>
                  </div>
                </div>
                <div className="px-muted">
                  ID: {inst.instance_id} · Template: {inst.template_id}
                </div>
                <div className="px-row-gap">
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    disabled={busyKey !== null}
                    onClick={() => void handleToggleInstance(inst)}
                  >
                    <span>{inst.enabled ? "Disable" : "Enable"}</span>
                  </PixelButton>
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>

      {/* Recent Dossiers & Safe Structured Markdown Viewer */}
      <div className="px-sidebar-stack" data-testid="research-dossiers-section">
        <div className="px-row-between">
          <strong>Recent Daily Dossiers</strong>
          <PixelBadge tone={dossiers.length > 0 ? BadgeTone.Working : BadgeTone.Off}>
            {dossiers.length}
          </PixelBadge>
        </div>
        {dossiers.length === 0 ? (
          <div className="px-muted">No daily research dossiers built yet.</div>
        ) : (
          <>
            <ul className="px-list">
              {dossiers.map((dos) => {
                const isSelected = selectedDossier?.dossier_id === dos.dossier_id;
                return (
                  <li
                    key={dos.dossier_id}
                    className="px-list-item"
                    data-testid={`dossier-item-${dos.dossier_id}`}
                  >
                    <div className="px-row-between">
                      <strong>{dos.title}</strong>
                      <div className="px-row-gap">
                        <PixelBadge tone={BadgeTone.Off}>{dos.dossier_date}</PixelBadge>
                        <PixelBadge tone={dos.changed_signal_count > 0 ? BadgeTone.Working : BadgeTone.Off}>
                          {dos.changed_signal_count} signal{dos.changed_signal_count === 1 ? "" : "s"}
                        </PixelBadge>
                      </div>
                    </div>
                    <div className="px-muted">{dos.push_summary}</div>
                    <div className="px-row-gap">
                      <PixelButton
                        variant={isSelected ? ButtonVariant.Primary : ButtonVariant.Ghost}
                        onClick={() => setSelectedDossierId(dos.dossier_id)}
                      >
                        <span>{isSelected ? "Viewing" : "Inspect Dossier"}</span>
                      </PixelButton>
                    </div>
                  </li>
                );
              })}
            </ul>

            {selectedDossier ? (
              <PixelFrame
                variant={FrameVariant.Recessed}
                className="px-card"
                data-testid="dossier-markdown-viewer"
              >
                <div className="px-row-between">
                  <strong>{selectedDossier.title}</strong>
                  <PixelBadge tone={BadgeTone.Off}>{selectedDossier.dossier_id}</PixelBadge>
                </div>
                {selectedMarkdownError ? (
                  <div className="px-muted" data-testid="dossier-markdown-error">{selectedMarkdownError}</div>
                ) : null}
                <div className="px-sidebar-stack" data-testid="dossier-markdown-blocks">
                  {markdownBlocks.map((block, idx) => {
                    if (block.kind === MarkdownBlockKind.Heading1) {
                      return <h4 key={idx} className="px-title">{renderSafeInlineMarkdown(block.text)}</h4>;
                    }
                    if (block.kind === MarkdownBlockKind.Heading2) {
                      return <h5 key={idx} className="px-title">{renderSafeInlineMarkdown(block.text)}</h5>;
                    }
                    if (block.kind === MarkdownBlockKind.Heading3) {
                      return <strong key={idx}>{renderSafeInlineMarkdown(block.text)}</strong>;
                    }
                    if (block.kind === MarkdownBlockKind.Bullet) {
                      return <div key={idx} className="px-muted">• {renderSafeInlineMarkdown(block.text)}</div>;
                    }
                    return <p key={idx} className="px-muted">{renderSafeInlineMarkdown(block.text)}</p>;
                  })}
                </div>

                {/* ADR-044 Action Cards */}
                <div className="px-sidebar-stack" data-testid="dossier-action-cards">
                  <strong>Governed Action Cards</strong>
                  {selectedDossier.action_cards.length === 0 ? (
                    <div className="px-muted">No action cards emitted for this dossier.</div>
                  ) : (
                    <ul className="px-list">
                      {selectedDossier.action_cards.map((card) => {
                        const requiresExactApproval =
                          card.requires_exact_digest_approval
                          || card.risk_tier === DossierActionCardRiskTier.ExactDigestApproval;
                        const isLocalDraft =
                          card.kind === DossierActionCardKind.LocalUnsentDraft
                          && card.risk_tier === DossierActionCardRiskTier.SessionLowRisk
                          && !requiresExactApproval;
                        const isBoundedNoteAppend =
                          card.kind === DossierActionCardKind.BoundedNoteAppend
                          && card.risk_tier === DossierActionCardRiskTier.SessionLowRisk
                          && !requiresExactApproval;
                        const savedDraftId = savedDraftByCardId[card.card_id];
                        return (
                          <li
                            key={card.card_id}
                            className="px-list-item"
                            data-testid={`dossier-action-card-${card.card_id}`}
                          >
                            <div className="px-row-between">
                              <strong>{card.title}</strong>
                              <div className="px-row-gap">
                                <PixelBadge tone={riskTierBadgeTone(card)}>
                                  {riskTierLabel(card)}
                                </PixelBadge>
                                <PixelBadge tone={BadgeTone.Off}>{card.kind}</PixelBadge>
                              </div>
                            </div>
                            <div className="px-muted">{card.summary}</div>
                            {isLocalDraft ? (
                              <div className="px-sidebar-stack">
                                <div className="px-row-gap">
                                  <PixelButton
                                    variant={ButtonVariant.Secondary}
                                    disabled={busyKey !== null || Boolean(savedDraftId)}
                                    onClick={() => void handleSaveLocalDraft(card)}
                                  >
                                    <span>
                                      {savedDraftId
                                        ? `Saved Draft (${savedDraftId})`
                                        : busyKey === `draft:${card.card_id}`
                                          ? "Saving Draft…"
                                          : "Save Local Unsent Draft"}
                                    </span>
                                  </PixelButton>
                                </div>
                                <details className="px-muted">
                                  <summary style={{ cursor: "pointer" }}>Advanced details</summary>
                                  <span>Policy tier: SESSION_LOW_RISK (local unsent draft only).</span>
                                </details>
                              </div>
                            ) : isBoundedNoteAppend ? (
                              <div className="px-muted" data-testid={`card-governance-note-${card.card_id}`}>
                                Can append to your configured local notes folder without sending anything out.
                                <details>
                                  <summary style={{ cursor: "pointer" }}>Advanced details</summary>
                                  <span>Policy tier: SESSION_LOW_RISK (bounded local note append).</span>
                                </details>
                              </div>
                            ) : (
                              <div className="px-muted" data-testid={`card-governance-note-${card.card_id}`}>
                                Waits for your explicit approval before making any external change.
                                <details>
                                  <summary style={{ cursor: "pointer" }}>Advanced details</summary>
                                  <span>Policy tier: exact-digest operator approval required.</span>
                                </details>
                              </div>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              </PixelFrame>
            ) : null}
          </>
        )}
      </div>
    </PixelFrame>
  );
}
