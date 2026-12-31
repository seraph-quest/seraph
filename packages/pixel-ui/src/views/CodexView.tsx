import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  CodexTab,
  CommunicationTonePreset,
  DreamingSuggestionAction,
  DreamingSuggestionDisposition,
  FrameVariant,
  PixelIconName,
  type CoachJournalItem,
  type DreamingCapabilitySuggestion,
  type DreamingStatusSnapshot,
  type EndOfDayReportItem,
  type FactProposalItem,
  type MemoryAuditReceiptItem,
  type MemoryProviderSummaryItem,
  type MemoryRecordItem,
  type TaskMemoryProposalItem,
  type UserProfileSnapshot,
} from "../types";
import { COMMUNICATION_TONE_OPTIONS, humanizeError } from "../lib/humanErrors";
import { ArtifactsDeskTab } from "../components/ArtifactsDeskTab";
import { ContextInspectorPanel } from "../components/ContextInspectorPanel";
import { EntityWikiTab } from "../components/EntityWikiTab";
import {
  PixelBadge,
  PixelButton,
  PixelFrame,
  PixelIcon,
  PixelMarkdown,
  PixelTabs,
} from "../components/primitives";

const CODEX_TABS = [
  { id: CodexTab.Memory, label: "Memory & Profile", icon: <PixelIcon name={PixelIconName.Codex} /> },
  { id: CodexTab.EntityWiki, label: "Entity Wiki", icon: <PixelIcon name={PixelIconName.Codex} /> },
  { id: CodexTab.Artifacts, label: "Artifacts & Builds", icon: <PixelIcon name={PixelIconName.QuestLog} /> },
];

export interface CodexViewProps {
  bridge: SeraphHostBridge;
}

function normalizeProviderTone(state?: string): BadgeTone {
  switch ((state || "").toLowerCase()) {
    case "ready":
      return BadgeTone.Ready;
    case "degraded":
      return BadgeTone.NeedsYou;
    case "blocked":
    case "unavailable":
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

function normalizeDispositionTone(disposition: DreamingSuggestionDisposition | string): BadgeTone {
  switch (disposition) {
    case DreamingSuggestionDisposition.Drafted:
      return BadgeTone.Ready;
    case DreamingSuggestionDisposition.Dismissed:
      return BadgeTone.Off;
    default:
      return BadgeTone.NeedsYou;
  }
}

export function CodexView({ bridge }: CodexViewProps) {
  const [query, setQuery] = useState("");
  const [profile, setProfile] = useState<UserProfileSnapshot | null>(null);
  const [records, setRecords] = useState<MemoryRecordItem[]>([]);
  const [proposals, setProposals] = useState<FactProposalItem[]>([]);
  const [journal, setJournal] = useState<CoachJournalItem[]>([]);
  const [providers, setProviders] = useState<MemoryProviderSummaryItem[]>([]);
  const [reports, setReports] = useState<EndOfDayReportItem[]>([]);
  const [dreaming, setDreaming] = useState<DreamingStatusSnapshot | null>(null);
  const [dreamingBusy, setDreamingBusy] = useState(false);
  const [dreamingMessage, setDreamingMessage] = useState<string | null>(null);
  const [suggestionBusyDigest, setSuggestionBusyDigest] = useState<string | null>(null);
  const [taskProposals, setTaskProposals] = useState<TaskMemoryProposalItem[]>([]);
  const [memoryActionBusyId, setMemoryActionBusyId] = useState<string | null>(null);
  const [memoryActionMessage, setMemoryActionMessage] = useState<string | null>(null);
  const [correctingId, setCorrectingId] = useState<string | null>(null);
  const [correctionDraft, setCorrectionDraft] = useState("");
  const [correctionLoadingId, setCorrectionLoadingId] = useState<string | null>(null);
  const [auditOpenId, setAuditOpenId] = useState<string | null>(null);
  const [auditLoadingId, setAuditLoadingId] = useState<string | null>(null);
  const [auditByMemoryId, setAuditByMemoryId] = useState<Record<string, MemoryAuditReceiptItem[]>>({});
  const [auditErrorByMemoryId, setAuditErrorByMemoryId] = useState<Record<string, string>>({});
  const [reportsRestricted, setReportsRestricted] = useState(false);
  const [selectedReport, setSelectedReport] = useState<EndOfDayReportItem | null>(null);
  const [activeTab, setActiveTab] = useState<CodexTab>(CodexTab.Memory);
  const [mobilePaired, setMobilePaired] = useState<boolean | null>(() =>
    bridge.getMobilePairingStatus ? null : false,
  );
  const [mobileScopeNote, setMobileScopeNote] = useState<string | null>(() =>
    bridge.getMobilePairingStatus
      ? "Full profile, memory search, dreaming controls, and plugin status are available on desktop/web; journal check-ins are active on paired mobile."
      : null,
  );
  const [selectedTonePreset, setSelectedTonePreset] = useState<CommunicationTonePreset>(
    CommunicationTonePreset.CalmDirect,
  );
  const [toneBusy, setToneBusy] = useState(false);
  const [toneMessage, setToneMessage] = useState<string | null>(null);
  const [toneError, setToneError] = useState(false);
  const [toneConflict, setToneConflict] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const loadGenRef = useRef(0);

  const loadCodex = useCallback(
    async (searchQuery: string) => {
      const gen = ++loadGenRef.current;
      setError(null);
      setReportsRestricted(false);
      const paired = await isMobilePairingActive(bridge);
      if (gen !== loadGenRef.current) return;
      setMobilePaired(paired);

      if (paired) {
        setProfile(null);
        setRecords([]);
        setProposals([]);
        setProviders([]);
        setReports([]);
        setSelectedReport(null);
        setDreaming(null);
        setDreamingMessage(null);
        setMemoryActionMessage(null);
        setTaskProposals([]);
        setAuditOpenId(null);
        setAuditLoadingId(null);
        setAuditByMemoryId({});
        setAuditErrorByMemoryId({});
        setCorrectingId(null);
        setCorrectionDraft("");
        setMobileScopeNote(
          "Full profile, memory search, dreaming controls, and plugin status are available on desktop/web; journal check-ins are active on paired mobile.",
        );
        const [journalRes] = await Promise.allSettled([
          bridge.apiFetch("/api/coach/journal/records", { cache: "no-store" }),
        ]);
        if (gen !== loadGenRef.current) return;
        if (journalRes.status === "fulfilled" && journalRes.value.ok) {
          const jData: unknown = await journalRes.value.json();
          if (gen === loadGenRef.current) {
            setJournal(Array.isArray(jData) ? (jData as CoachJournalItem[]) : []);
          }
        } else {
          const authFailed =
            journalRes.status === "fulfilled"
            && (journalRes.value.status === 401 || journalRes.value.status === 403);
          setError(
            authFailed
              ? "Tailscale pairing expired or rejected when loading Coach journal."
              : "Could not refresh Coach journal on paired mobile.",
          );
        }
        return;
      }

      setMobileScopeNote(null);
      const qParam = searchQuery.trim() ? `&q=${encodeURIComponent(searchQuery.trim())}` : "";
      const results = await Promise.allSettled([
        bridge.apiFetch("/api/user/profile", { cache: "no-store" }),
        bridge.apiFetch(`/api/memory/records?limit=20${qParam}`, { cache: "no-store" }),
        bridge.apiFetch("/api/memory/fact-proposals?status=proposed&limit=20", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/records", { cache: "no-store" }),
        bridge.apiFetch("/api/memory/providers", { cache: "no-store" }),
        bridge.apiFetch("/api/reports/end-of-day?limit=10", { cache: "no-store" }),
        bridge.apiFetch("/api/memory/dreaming/status", { cache: "no-store" }),
        bridge.apiFetch("/api/memory/task-proposals", { cache: "no-store" }),
      ]);
      if (gen !== loadGenRef.current) return;

      const [profileRes, memRes, propRes, journalRes, providersRes, reportRes, dreamRes, taskPropRes] = results;
      const allFailed = results.every((r) => r.status === "rejected" || !r.value.ok);
      if (allFailed) {
        const authFailed = results.some(
          (r) => r.status === "fulfilled" && (r.value.status === 401 || r.value.status === 403),
        );
        setError(
          authFailed
            ? "Operator sign-in required to load Memory, profile, and reports."
            : "Could not refresh Memory, profile, and reports.",
        );
        return;
      }

      if (profileRes.status === "fulfilled" && profileRes.value.ok) {
        const nextProfile = (await profileRes.value.json()) as UserProfileSnapshot;
        setProfile(nextProfile);
        const storedTone = nextProfile.communication_tone_preset;
        if (
          storedTone === CommunicationTonePreset.CalmDirect
          || storedTone === CommunicationTonePreset.WarmCoach
          || storedTone === CommunicationTonePreset.LightRpgCompanion
        ) {
          setSelectedTonePreset(storedTone);
        }
        setToneConflict(false);
        setToneError(false);
      }

      if (memRes.status === "fulfilled" && memRes.value.ok) {
        const memData = (await memRes.value.json()) as { records?: MemoryRecordItem[] };
        setRecords(Array.isArray(memData.records) ? memData.records : []);
      }

      if (propRes.status === "fulfilled" && propRes.value.ok) {
        const propData: unknown = await propRes.value.json();
        if (Array.isArray(propData)) {
          setProposals(propData as FactProposalItem[]);
        } else if (propData && typeof propData === "object") {
          const obj = propData as { proposals?: unknown; items?: unknown };
          const list = Array.isArray(obj.proposals)
            ? obj.proposals
            : Array.isArray(obj.items)
              ? obj.items
              : [];
          setProposals(list as FactProposalItem[]);
        }
      }

      if (journalRes.status === "fulfilled" && journalRes.value.ok) {
        const jData: unknown = await journalRes.value.json();
        setJournal(Array.isArray(jData) ? (jData as CoachJournalItem[]) : []);
      }

      if (providersRes.status === "fulfilled" && providersRes.value.ok) {
        const pData = (await providersRes.value.json()) as {
          providers?: MemoryProviderSummaryItem[];
        };
        setProviders(Array.isArray(pData.providers) ? pData.providers : []);
      }

      if (reportRes.status === "fulfilled") {
        if (reportRes.value.status === 403) {
          setReportsRestricted(true);
          setReports([]);
        } else if (reportRes.value.ok) {
          const rData = (await reportRes.value.json()) as { items?: EndOfDayReportItem[] };
          setReports(Array.isArray(rData.items) ? rData.items : []);
        }
      }

      if (dreamRes.status === "fulfilled" && dreamRes.value.ok) {
        const dData = (await dreamRes.value.json()) as DreamingStatusSnapshot;
        if (dData && typeof dData === "object") {
          setDreaming({
            ...dData,
            episode_id: dData.episode_id ?? null,
            sources: dData.sources && typeof dData.sources === "object" ? dData.sources : {},
            capability_suggestions: Array.isArray(dData.capability_suggestions)
              ? dData.capability_suggestions
              : [],
          });
        }
      }

      if (taskPropRes.status === "fulfilled" && taskPropRes.value.ok) {
        const tData = (await taskPropRes.value.json()) as { proposals?: TaskMemoryProposalItem[] };
        setTaskProposals(Array.isArray(tData.proposals) ? tData.proposals : []);
      }
    },
    [bridge],
  );

  useEffect(() => {
    void loadCodex("");
  }, [loadCodex]);

  const handleReviewProposal = async (
    proposal: FactProposalItem,
    action: "accept" | "reject",
  ) => {
    setError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/memory/fact-proposals/${encodeURIComponent(proposal.id)}/review`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action,
            expected_revision: proposal.revision,
            expected_preview_digest: proposal.preview_digest,
          }),
        },
      );
      if (!resp.ok) {
        setError(`Fact proposal review failed (${resp.status}).`);
        return;
      }
      await loadCodex(query);
    } catch {
      setError("Could not review fact proposal.");
    }
  };

  const handleInspectReport = async (episodeId: string) => {
    setError(null);
    try {
      const resp = await bridge.apiFetch(`/api/reports/end-of-day/${encodeURIComponent(episodeId)}`, {
        cache: "no-store",
      });
      if (!resp.ok) {
        setError(`Could not open report (${resp.status}).`);
        return;
      }
      setSelectedReport((await resp.json()) as EndOfDayReportItem);
    } catch {
      setError("Could not load end-of-day report.");
    }
  };

  const handleRunDreaming = async () => {
    setDreamingBusy(true);
    setDreamingMessage(null);
    setError(null);
    try {
      const resp = await bridge.apiFetch("/api/memory/dreaming/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!resp.ok) {
        const detail = (await resp.json().catch(() => null)) as { detail?: { reason?: string; code?: string } } | null;
        const reason = detail?.detail?.reason || detail?.detail?.code || `status ${resp.status}`;
        setDreamingMessage(`Learned rules run blocked or failed (${reason}).`);
        return;
      }
      const payload = (await resp.json().catch(() => null)) as { outcome?: string; reason?: string | null } | null;
      const outcome = (payload?.outcome || "succeeded").toLowerCase();
      const reasonSuffix = payload?.reason ? ` (${payload.reason})` : "";
      switch (outcome) {
        case "succeeded":
          setDreamingMessage("Learned rules synthesis completed.");
          break;
        case "partially_succeeded":
          setDreamingMessage(`Learned rules partially succeeded${reasonSuffix}.`);
          break;
        case "skipped":
          setDreamingMessage(`Learned rules skipped${reasonSuffix}.`);
          break;
        case "timed_out":
          setDreamingMessage(`Learned rules timed out${reasonSuffix}.`);
          break;
        case "failed":
        case "blocked":
          setDreamingMessage(`Learned rules ${outcome}${reasonSuffix}.`);
          break;
        default:
          setDreamingMessage(`Learned rules finished with outcome: ${outcome}${reasonSuffix}.`);
      }
      await loadCodex(query);
    } catch {
      setDreamingMessage("Could not run Learned Rules synthesis.");
    } finally {
      setDreamingBusy(false);
    }
  };

  const handleSuggestionDisposition = async (
    suggestion: DreamingCapabilitySuggestion,
    action: DreamingSuggestionAction,
  ) => {
    if (!dreaming?.episode_id) return;
    setSuggestionBusyDigest(suggestion.suggestion_digest);
    setDreamingMessage(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/memory/dreaming/suggestions/${encodeURIComponent(dreaming.episode_id)}/disposition`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action,
            suggestion_digest: suggestion.suggestion_digest,
            target_type: suggestion.target_type,
            objective: suggestion.objective,
            rationale: suggestion.rationale,
          }),
        },
      );
      if (!resp.ok) {
        setDreamingMessage(`Suggestion ${action} failed (${resp.status}).`);
        return;
      }
      setDreamingMessage(
        action === DreamingSuggestionAction.Draft
          ? "Saved inert review draft under evolution/drafts."
          : "Suggestion dismissed.",
      );
      await loadCodex(query);
    } catch {
      setDreamingMessage(`Could not ${action} suggestion.`);
    } finally {
      setSuggestionBusyDigest(null);
    }
  };

  const fetchAuditReceipts = useCallback(
    async (memoryId: string) => {
      setAuditLoadingId(memoryId);
      setAuditErrorByMemoryId((prev) => {
        const next = { ...prev };
        delete next[memoryId];
        return next;
      });
      try {
        const resp = await bridge.apiFetch(
          `/api/memory/audit?memory_id=${encodeURIComponent(memoryId)}&limit=5`,
          { cache: "no-store" },
        );
        if (!resp.ok) {
          setAuditErrorByMemoryId((prev) => ({
            ...prev,
            [memoryId]: `Could not load audit receipts (${resp.status}).`,
          }));
          return;
        }
        const data = (await resp.json()) as { events?: MemoryAuditReceiptItem[] };
        setAuditByMemoryId((prev) => ({
          ...prev,
          [memoryId]: Array.isArray(data.events) ? data.events : [],
        }));
      } catch {
        setAuditErrorByMemoryId((prev) => ({
          ...prev,
          [memoryId]: "Could not load audit receipts.",
        }));
      } finally {
        setAuditLoadingId((current) => (current === memoryId ? null : current));
      }
    },
    [bridge],
  );

  const handleOpenCorrect = async (rec: MemoryRecordItem) => {
    setCorrectionLoadingId(rec.id);
    setMemoryActionMessage(null);
    try {
      const resp = await bridge.apiFetch(`/api/memory/records/${encodeURIComponent(rec.id)}`, {
        cache: "no-store",
      });
      if (!resp.ok) {
        setMemoryActionMessage(`Could not load full memory content (${resp.status}).`);
        return;
      }
      const detail = (await resp.json()) as {
        content?: string;
        content_truncated?: boolean;
        summary?: string | null;
      };
      if (detail.content_truncated) {
        setMemoryActionMessage("Full memory content is truncated and cannot be safely overwritten inline.");
        return;
      }
      if (typeof detail.content !== "string") {
        setMemoryActionMessage("Full memory content unavailable for inline editing.");
        return;
      }
      setCorrectingId(rec.id);
      setCorrectionDraft(detail.content);
    } catch {
      setMemoryActionMessage("Could not load full memory content for editing.");
    } finally {
      setCorrectionLoadingId((current) => (current === rec.id ? null : current));
    }
  };

  const handlePinMemory = async (rec: MemoryRecordItem) => {
    setMemoryActionBusyId(rec.id);
    setMemoryActionMessage(null);
    try {
      const resp = await bridge.apiFetch(`/api/memory/${encodeURIComponent(rec.id)}/pin`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "Pinned from Memory view" }),
      });
      if (!resp.ok) {
        setMemoryActionMessage(`Pin failed (${resp.status}).`);
        return;
      }
      setMemoryActionMessage("Memory pinned.");
      await loadCodex(query);
      if (auditOpenId === rec.id) {
        await fetchAuditReceipts(rec.id);
      } else {
        setAuditByMemoryId((prev) => {
          const next = { ...prev };
          delete next[rec.id];
          return next;
        });
      }
    } catch {
      setMemoryActionMessage("Could not pin memory.");
    } finally {
      setMemoryActionBusyId(null);
    }
  };

  const handleForgetMemory = async (rec: MemoryRecordItem) => {
    setMemoryActionBusyId(rec.id);
    setMemoryActionMessage(null);
    try {
      const resp = await bridge.apiFetch(`/api/memory/${encodeURIComponent(rec.id)}/forget`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "Archived from Memory view", mode: "archive" }),
      });
      if (!resp.ok) {
        setMemoryActionMessage(`Forget failed (${resp.status}).`);
        return;
      }
      setMemoryActionMessage("Memory archived.");
      setAuditByMemoryId((prev) => {
        const next = { ...prev };
        delete next[rec.id];
        return next;
      });
      if (auditOpenId === rec.id) {
        setAuditOpenId(null);
      }
      await loadCodex(query);
    } catch {
      setMemoryActionMessage("Could not archive memory.");
    } finally {
      setMemoryActionBusyId(null);
    }
  };

  const handleCorrectMemory = async (rec: MemoryRecordItem, event: FormEvent) => {
    event.preventDefault();
    const trimmed = correctionDraft.trim();
    if (!trimmed) return;
    setMemoryActionBusyId(rec.id);
    setMemoryActionMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/memory/corrections", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content: trimmed,
          kind: rec.kind,
          corrects_memory_id: rec.id,
          reason: "Corrected from Memory view",
        }),
      });
      if (!resp.ok) {
        setMemoryActionMessage(`Correction failed (${resp.status}).`);
        return;
      }
      setCorrectingId(null);
      setCorrectionDraft("");
      setMemoryActionMessage("Correction saved.");
      await loadCodex(query);
      if (auditOpenId === rec.id) {
        await fetchAuditReceipts(rec.id);
      } else {
        setAuditByMemoryId((prev) => {
          const next = { ...prev };
          delete next[rec.id];
          return next;
        });
      }
    } catch {
      setMemoryActionMessage("Could not save correction.");
    } finally {
      setMemoryActionBusyId(null);
    }
  };

  const handleToggleAudit = async (rec: MemoryRecordItem) => {
    if (auditOpenId === rec.id) {
      setAuditOpenId(null);
      return;
    }
    setAuditOpenId(rec.id);
    setMemoryActionMessage(null);
    await fetchAuditReceipts(rec.id);
  };

  const soulEntries = Object.entries(profile?.soul_sections ?? {}).filter(
    ([, val]) => typeof val === "string" && val.trim().length > 0,
  );
  const handleSaveTonePreset = async () => {
    if (!profile?.soul_revision || toneBusy || toneConflict) return;
    setToneBusy(true);
    setToneMessage(null);
    setToneError(false);
    setToneConflict(false);
    try {
      const resp = await bridge.apiFetch("/api/user/profile/tone", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          preset: selectedTonePreset,
          expected_revision: profile.soul_revision,
        }),
      });
      if (resp.status === 409) {
        setToneConflict(true);
        setToneError(true);
        setToneMessage("Your profile changed elsewhere. Reload to get the latest version before saving.");
        return;
      }
      if (!resp.ok) {
        setToneError(true);
        const payload = (await resp.json().catch(() => ({}))) as { detail?: unknown };
        let raw = `Could not save communication style (HTTP ${resp.status}).`;
        if (typeof payload.detail === "string" && payload.detail.trim()) {
          raw = payload.detail;
        } else if (payload.detail && typeof payload.detail === "object") {
          const obj = payload.detail as { message?: unknown; code?: unknown };
          if (typeof obj.message === "string" && obj.message.trim()) {
            raw = obj.message;
          } else if (typeof obj.code === "string" && obj.code.trim()) {
            raw = obj.code;
          }
        }
        setToneMessage(humanizeError(raw, resp.status).summary);
        return;
      }
      const updated = (await resp.json()) as UserProfileSnapshot;
      setProfile(updated);
      setToneError(false);
      setToneConflict(false);
      const label =
        COMMUNICATION_TONE_OPTIONS.find((opt) => opt.preset === selectedTonePreset)?.label
        ?? "selected style";
      setToneMessage(`Saved "${label}" style.`);
    } catch {
      setToneError(true);
      setToneMessage(humanizeError("network error").summary);
    } finally {
      setToneBusy(false);
    }
  };

  const activeToneOption =
    COMMUNICATION_TONE_OPTIONS.find((opt) => opt.preset === selectedTonePreset)
    ?? COMMUNICATION_TONE_OPTIONS[0];

  const dreamingSourcesText = dreaming
    ? Object.entries(dreaming.sources)
        .filter(([, count]) => count > 0)
        .map(([name, count]) => `${name}: ${count}`)
        .join(" · ")
    : "";

  const isDesktopReady = mobilePaired === false;

  const memoryGrid = (
    <div className="px-panel-grid" data-testid="codex-memory-panel">
      <div className="px-sidebar-stack">
        {isDesktopReady ? (
          <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="memory-soul-card">
            <div className="px-row-between">
              <h2 className="px-title">What Seraph Knows</h2>
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadCodex(query)}>
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
            </div>
            {profile?.name ? (
              <div className="px-muted">Name: {profile.name}</div>
            ) : null}
            {soulEntries.length === 0 ? (
              <div className="px-muted">
                No curated profile notes recorded yet. Tell Seraph what matters to you in chat.
              </div>
            ) : (
              <ul className="px-list">
                {soulEntries.map(([section, body]) => (
                  <li key={section} className="px-list-item">
                    <div className="px-label">{section}</div>
                    <PixelMarkdown content={body} className="px-msg-body" />
                  </li>
                ))}
              </ul>
            )}
            <div className="px-list-item" data-testid="tone-preset-picker">
              <div className="px-row-between">
                <strong className="px-label">Communication Style</strong>
                {profile?.communication_tone_preset ? (
                  <PixelBadge tone={BadgeTone.Ready}>
                    {COMMUNICATION_TONE_OPTIONS.find((o) => o.preset === profile.communication_tone_preset)?.label ?? "Custom"}
                  </PixelBadge>
                ) : null}
              </div>
              <div className="px-row-gap" role="radiogroup" aria-label="Communication style presets">
                {COMMUNICATION_TONE_OPTIONS.map((opt) => (
                  <PixelButton
                    key={opt.preset}
                    role="radio"
                    variant={selectedTonePreset === opt.preset ? ButtonVariant.Primary : ButtonVariant.Secondary}
                    aria-checked={selectedTonePreset === opt.preset}
                    onClick={() => {
                      setSelectedTonePreset(opt.preset);
                      if (!toneConflict) {
                        setToneMessage(null);
                        setToneError(false);
                      }
                    }}
                  >
                    <span>{opt.label}</span>
                  </PixelButton>
                ))}
              </div>
              <div className="px-muted" data-testid="tone-preset-preview">
                <strong>Preview:</strong> {activeToneOption.preview}
              </div>
              {toneMessage ? (
                <div className="px-muted" role={toneError || toneConflict ? "alert" : "status"}>
                  {toneMessage}
                </div>
              ) : null}
              <div className="px-row-gap">
                <PixelButton
                  variant={ButtonVariant.Primary}
                  disabled={toneBusy || !profile?.soul_revision || toneConflict}
                  onClick={() => void handleSaveTonePreset()}
                >
                  <span>{toneBusy ? "Saving..." : "Save Style"}</span>
                </PixelButton>
                {toneConflict ? (
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    onClick={() => void loadCodex(query)}
                  >
                    <span>Reload Profile</span>
                  </PixelButton>
                ) : null}
              </div>
            </div>
          </PixelFrame>
        ) : null}

        <PixelFrame variant={FrameVariant.Gold} className="px-card">
          <div className="px-row-between">
            <h2 className="px-title">Memories</h2>
            {mobilePaired ? (
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadCodex(query)}>
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
            ) : null}
          </div>
          {error ? <div className="px-muted" role="alert">{error}</div> : null}
          {memoryActionMessage && isDesktopReady ? (
            <div className="px-muted" role="status">{memoryActionMessage}</div>
          ) : null}
          {mobilePaired === null ? (
            <div className="px-muted" data-testid="memory-checking-device">Checking device access...</div>
          ) : mobilePaired ? (
            <div className="px-muted" data-testid="memory-mobile-scope-note">{mobileScopeNote}</div>
          ) : (
            <>
              <form
                className="px-composer-row"
                onSubmit={(e: FormEvent) => {
                  e.preventDefault();
                  void loadCodex(query);
                }}
              >
                <input
                  type="search"
                  className="px-input"
                  aria-label="Filter memory records"
                  placeholder="Search memories..."
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
                <PixelButton type="submit" variant={ButtonVariant.Secondary}>
                  <span>Search</span>
                </PixelButton>
              </form>
              {records.length === 0 ? (
                <div className="px-muted">No memory records matched.</div>
              ) : (
                <ul className="px-list">
                  {records.map((rec) => {
                    const preview = rec.summary?.trim() || rec.content?.trim() || "(no preview)";
                    const busyThis = memoryActionBusyId === rec.id;
                    const auditEvents = auditByMemoryId[rec.id];
                    const isPinned = Boolean(rec.pinned || rec.is_pinned);
                    return (
                      <li key={rec.id} className="px-list-item" data-testid={`memory-record-${rec.id}`}>
                        <div className="px-row-between">
                          <span className="px-label">{rec.kind}</span>
                          <div className="px-row-gap">
                            {isPinned ? <PixelBadge tone={BadgeTone.Working}>Pinned</PixelBadge> : null}
                            <PixelBadge tone={BadgeTone.Ready}>{rec.status}</PixelBadge>
                          </div>
                        </div>
                        <PixelMarkdown content={preview} className="px-msg-body" />
                        <div className="px-row-gap">
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            disabled={busyThis}
                            onClick={() => void handlePinMemory(rec)}
                          >
                            <span>Pin</span>
                          </PixelButton>
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            disabled={busyThis || correctionLoadingId === rec.id}
                            onClick={() => void handleOpenCorrect(rec)}
                          >
                            <span>{correctionLoadingId === rec.id ? "Loading..." : "Correct"}</span>
                          </PixelButton>
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            disabled={busyThis}
                            onClick={() => void handleToggleAudit(rec)}
                          >
                            <span>Audit</span>
                          </PixelButton>
                          <PixelButton
                            variant={ButtonVariant.Danger}
                            disabled={busyThis}
                            onClick={() => void handleForgetMemory(rec)}
                          >
                            <span>Forget</span>
                          </PixelButton>
                        </div>
                        {correctingId === rec.id ? (
                          <form
                            className="px-composer-row"
                            onSubmit={(e) => void handleCorrectMemory(rec, e)}
                          >
                            <input
                              type="text"
                              className="px-input"
                              aria-label="Corrected memory content"
                              value={correctionDraft}
                              onChange={(e) => setCorrectionDraft(e.target.value)}
                            />
                            <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={busyThis || !correctionDraft.trim()}>
                              <span>Save</span>
                            </PixelButton>
                            <PixelButton
                              variant={ButtonVariant.Ghost}
                              onClick={() => {
                                setCorrectingId(null);
                                setCorrectionDraft("");
                              }}
                            >
                              <span>Cancel</span>
                            </PixelButton>
                          </form>
                        ) : null}
                        {auditOpenId === rec.id ? (
                          <div className="px-muted" data-testid={`memory-audit-${rec.id}`}>
                            {auditLoadingId === rec.id ? (
                              <span>Loading audit receipts...</span>
                            ) : auditErrorByMemoryId[rec.id] ? (
                              <span role="alert">{auditErrorByMemoryId[rec.id]}</span>
                            ) : !auditEvents || auditEvents.length === 0 ? (
                              <span>No audit receipts recorded yet.</span>
                            ) : (
                              <ul className="px-list">
                                {auditEvents.map((ev, idx) => (
                                  <li key={ev.id ?? `${ev.event_type}-${idx}`}>
                                    <strong>{ev.event_type}</strong>
                                    {ev.summary ? ` · ${ev.summary}` : ""}
                                  </li>
                                ))}
                              </ul>
                            )}
                          </div>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          )}
        </PixelFrame>
      </div>

      <div className="px-sidebar-stack">
        {isDesktopReady ? <ContextInspectorPanel bridge={bridge} mobileLocked={!isDesktopReady} /> : null}

        {isDesktopReady ? (
          <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="memory-dreaming-card">
            <div className="px-row-between">
              <h3 className="px-title">Learned Rules</h3>
              <PixelButton
                variant={ButtonVariant.Primary}
                disabled={dreamingBusy}
                onClick={() => void handleRunDreaming()}
              >
                <PixelIcon name={PixelIconName.Refresh} />
                <span>{dreamingBusy ? "Running..." : "Run Now"}</span>
              </PixelButton>
            </div>
            {dreamingMessage ? (
              <div className="px-muted" role="status">{dreamingMessage}</div>
            ) : null}
            {!dreaming || !dreaming.has_run ? (
              <div className="px-muted">Not yet run. Run Now to synthesize cross-source memories.</div>
            ) : (
              <>
                <div className="px-muted">
                  Last run: {dreaming.last_run_at || "recent"} · Stored {dreaming.stored_count} ({dreaming.created_count} created, {dreaming.merged_count} merged)
                </div>
                {dreaming.summary ? <div>{dreaming.summary}</div> : null}
                {dreamingSourcesText ? (
                  <div className="px-muted">Sources: {dreamingSourcesText}</div>
                ) : null}
                {dreaming.capability_suggestions.length > 0 ? (
                  <ul className="px-list">
                    {dreaming.capability_suggestions.map((suggestion) => {
                      const isPending = suggestion.disposition === DreamingSuggestionDisposition.Pending;
                      const busySug = suggestionBusyDigest === suggestion.suggestion_digest;
                      return (
                        <li
                          key={suggestion.suggestion_digest}
                          className="px-list-item"
                          data-testid={`dreaming-suggestion-${suggestion.suggestion_digest}`}
                        >
                          <div className="px-row-between">
                            <span className="px-label">{suggestion.target_type}</span>
                            <PixelBadge tone={normalizeDispositionTone(suggestion.disposition)}>
                              {suggestion.disposition}
                            </PixelBadge>
                          </div>
                          <div><strong>{suggestion.objective}</strong></div>
                          <div className="px-muted">{suggestion.rationale}</div>
                          {suggestion.draft_handle ? (
                            <div className="px-muted">Draft: {suggestion.draft_handle}</div>
                          ) : null}
                          {isPending && dreaming.episode_id ? (
                            <div className="px-row-gap">
                              <PixelButton
                                variant={ButtonVariant.Secondary}
                                disabled={busySug}
                                onClick={() => void handleSuggestionDisposition(suggestion, DreamingSuggestionAction.Draft)}
                              >
                                <PixelIcon name={PixelIconName.Check} />
                                <span>Draft</span>
                              </PixelButton>
                              <PixelButton
                                variant={ButtonVariant.Danger}
                                disabled={busySug}
                                onClick={() => void handleSuggestionDisposition(suggestion, DreamingSuggestionAction.Dismiss)}
                              >
                                <PixelIcon name={PixelIconName.Close} />
                                <span>Dismiss</span>
                              </PixelButton>
                            </div>
                          ) : null}
                        </li>
                      );
                    })}
                  </ul>
                ) : null}
              </>
            )}
          </PixelFrame>
        ) : null}

        {isDesktopReady ? (
          <PixelFrame className="px-card" data-testid="memory-plugins-card">
            <h3 className="px-title">Memory Plugins</h3>
            <ul className="px-list">
              <li className="px-list-item">
                <div className="px-row-between">
                  <strong>Built-in Guardian Memory (Canonical)</strong>
                  <PixelBadge tone={BadgeTone.Ready}>Ready</PixelBadge>
                </div>
                <div className="px-muted">
                  Stores your profile notes, saved memories, and past conversations locally. External memory plugins add extra context without replacing what you confirm.
                </div>
              </li>
              {providers.map((provider) => (
                <li key={provider.name} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{provider.name}</strong>
                    <PixelBadge tone={normalizeProviderTone(provider.runtime_state)}>
                      {provider.runtime_state || (provider.configured ? "configured" : "off")}
                    </PixelBadge>
                  </div>
                  <div className="px-muted">
                    {provider.provider_kind}
                    {provider.capabilities && provider.capabilities.length > 0
                      ? ` · ${provider.capabilities.join(", ")}`
                      : ""}
                  </div>
                </li>
              ))}
            </ul>
          </PixelFrame>
        ) : null}

        {isDesktopReady && proposals.length > 0 ? (
          <PixelFrame className="px-card" data-testid="memory-proposals-card">
            <h3 className="px-title">Pending Memory Reviews ({proposals.length})</h3>
            <ul className="px-list">
              {proposals.map((prop) => (
                <li key={prop.id} className="px-list-item">
                  <div className="px-label">
                    {prop.entity_name || "Entity"} · {prop.predicate}
                  </div>
                  <div>{prop.value_text}</div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      onClick={() => void handleReviewProposal(prop, "accept")}
                    >
                      <PixelIcon name={PixelIconName.Check} />
                      <span>Accept</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Danger}
                      onClick={() => void handleReviewProposal(prop, "reject")}
                    >
                      <PixelIcon name={PixelIconName.Close} />
                      <span>Reject</span>
                    </PixelButton>
                  </div>
                </li>
              ))}
            </ul>
          </PixelFrame>
        ) : null}

        {isDesktopReady ? (
          <PixelFrame className="px-card" data-testid="memory-lessons-card">
            <h3 className="px-title">Lessons &amp; Procedure Recommendations</h3>
            {taskProposals.length === 0 ? (
              <div className="px-muted">No learned task lessons or procedure recommendations yet.</div>
            ) : (
              <ul className="px-list">
                {taskProposals.map((item) => (
                  <li key={item.proposal_id} className="px-list-item">
                    <div className="px-row-between">
                      <span className="px-label">{item.schema_version || item.memory_kind || "proposal"}</span>
                      <PixelBadge tone={item.status === "accepted" ? BadgeTone.Ready : BadgeTone.NeedsYou}>
                        {item.status}
                      </PixelBadge>
                    </div>
                    {item.preview_text ? <div>{item.preview_text}</div> : null}
                    {item.preferred_capability_id ? (
                      <div className="px-muted">Capability: {item.preferred_capability_id}</div>
                    ) : null}
                    {item.reason_code ? (
                      <div className="px-muted">Note: {item.reason_code}</div>
                    ) : null}
                  </li>
                ))}
              </ul>
            )}
          </PixelFrame>
        ) : null}

        <PixelFrame className="px-card" data-testid="memory-journal-card">
          <h3 className="px-title">Coach Journal ({journal.length})</h3>
          {journal.length === 0 ? (
            <div className="px-muted">No coach journal entries recorded yet.</div>
          ) : (
            <ul className="px-list">
              {journal.map((entry) => (
                <li key={entry.record.id} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{entry.record.title || entry.record.id}</strong>
                    <PixelBadge tone={BadgeTone.Working}>{entry.record.status}</PixelBadge>
                  </div>
                  <div className="px-muted">{entry.record.type}</div>
                </li>
              ))}
            </ul>
          )}
        </PixelFrame>

        {isDesktopReady ? (
          <PixelFrame className="px-card" data-testid="memory-reports-card">
            <h3 className="px-title">End-of-Day Reports</h3>
            {reportsRestricted ? (
              <div className="px-muted">
                End-of-day reports are restricted to local host sessions.
              </div>
            ) : reports.length === 0 ? (
              <div className="px-muted">No end-of-day reports recorded yet.</div>
            ) : (
              <ul className="px-list">
                {reports.map((report) => (
                  <li key={report.episode_id} className="px-list-item">
                    <div className="px-row-between">
                      <span>{report.title || report.date || report.report_date || report.episode_id}</span>
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        onClick={() => void handleInspectReport(report.episode_id)}
                      >
                        <span>Open</span>
                      </PixelButton>
                    </div>
                  </li>
                ))}
              </ul>
            )}
            {selectedReport ? (
              <PixelFrame variant={FrameVariant.Recessed} className="px-card">
                <div className="px-row-between">
                  <span className="px-label">
                    {selectedReport.title || selectedReport.date || selectedReport.report_date || selectedReport.episode_id}
                  </span>
                  <PixelButton variant={ButtonVariant.Ghost} onClick={() => setSelectedReport(null)}>
                    <PixelIcon name={PixelIconName.Close} />
                  </PixelButton>
                </div>
                <pre className="px-msg-body">{selectedReport.body || "(empty report)"}</pre>
              </PixelFrame>
            ) : null}
          </PixelFrame>
        ) : null}
      </div>
    </div>
  );

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "12px" }} data-testid="codex-view">
      {isDesktopReady ? (
        <div className="px-row-between">
          <PixelTabs
            tabs={CODEX_TABS}
            active={activeTab}
            onSelect={setActiveTab}
            ariaLabel="Codex Sections"
          />
        </div>
      ) : null}
      {isDesktopReady && activeTab === CodexTab.EntityWiki ? (
        <EntityWikiTab bridge={bridge} mobileLocked={mobilePaired} />
      ) : isDesktopReady && activeTab === CodexTab.Artifacts ? (
        <ArtifactsDeskTab bridge={bridge} mobileLocked={mobilePaired} />
      ) : (
        memoryGrid
      )}
    </div>
  );
}
