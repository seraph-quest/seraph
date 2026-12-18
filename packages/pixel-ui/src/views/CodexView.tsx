import { useCallback, useEffect, useState, type FormEvent } from "react";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  type CoachJournalItem,
  type EndOfDayReportItem,
  type FactProposalItem,
  type MemoryProviderSummaryItem,
  type MemoryRecordItem,
  type UserProfileSnapshot,
} from "../types";
import {
  PixelBadge,
  PixelButton,
  PixelFrame,
  PixelIcon,
  PixelMarkdown,
} from "../components/primitives";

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

export function CodexView({ bridge }: CodexViewProps) {
  const [query, setQuery] = useState("");
  const [profile, setProfile] = useState<UserProfileSnapshot | null>(null);
  const [records, setRecords] = useState<MemoryRecordItem[]>([]);
  const [proposals, setProposals] = useState<FactProposalItem[]>([]);
  const [journal, setJournal] = useState<CoachJournalItem[]>([]);
  const [providers, setProviders] = useState<MemoryProviderSummaryItem[]>([]);
  const [reports, setReports] = useState<EndOfDayReportItem[]>([]);
  const [reportsRestricted, setReportsRestricted] = useState(false);
  const [selectedReport, setSelectedReport] = useState<EndOfDayReportItem | null>(null);
  const [mobileScopeNote, setMobileScopeNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadCodex = useCallback(
    async (searchQuery: string) => {
      setError(null);
      setReportsRestricted(false);
      const mobilePaired = await isMobilePairingActive(bridge);

      if (mobilePaired) {
        setMobileScopeNote(
          "Full profile (soul.md), canonical memory search, and plugin status are available on desktop/web; Coach journal is active on paired mobile.",
        );
        const [journalRes] = await Promise.allSettled([
          bridge.apiFetch("/api/coach/journal/records", { cache: "no-store" }),
        ]);
        if (journalRes.status === "fulfilled" && journalRes.value.ok) {
          const jData: unknown = await journalRes.value.json();
          setJournal(Array.isArray(jData) ? (jData as CoachJournalItem[]) : []);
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
      ]);

      const [profileRes, memRes, propRes, journalRes, providersRes, reportRes] = results;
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
        setProfile((await profileRes.value.json()) as UserProfileSnapshot);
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

  const soulEntries = Object.entries(profile?.soul_sections ?? {}).filter(
    ([, val]) => typeof val === "string" && val.trim().length > 0,
  );

  return (
    <div className="px-panel-grid" data-testid="codex-view">
      <div className="px-sidebar-stack">
        {!mobileScopeNote ? (
          <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="memory-soul-card">
            <div className="px-row-between">
              <h2 className="px-title">What Seraph Knows (soul.md)</h2>
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadCodex(query)}>
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
            </div>
            {profile?.name ? (
              <div className="px-muted">Operator: {profile.name}</div>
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
          </PixelFrame>
        ) : null}

        <PixelFrame variant={FrameVariant.Gold} className="px-card">
          <div className="px-row-between">
            <h2 className="px-title">Memories</h2>
            {mobileScopeNote ? (
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadCodex(query)}>
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
            ) : null}
          </div>
          {error ? <div className="px-muted" role="alert">{error}</div> : null}
          {mobileScopeNote ? (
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
                    return (
                      <li key={rec.id} className="px-list-item">
                        <div className="px-row-between">
                          <span className="px-label">{rec.kind}</span>
                          <PixelBadge tone={BadgeTone.Ready}>{rec.status}</PixelBadge>
                        </div>
                        <PixelMarkdown content={preview} className="px-msg-body" />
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
        {!mobileScopeNote ? (
          <PixelFrame className="px-card" data-testid="memory-plugins-card">
            <h3 className="px-title">Memory Plugins</h3>
            <ul className="px-list">
              <li className="px-list-item">
                <div className="px-row-between">
                  <strong>Built-in Guardian Memory (Canonical)</strong>
                  <PixelBadge tone={BadgeTone.Ready}>Ready</PixelBadge>
                </div>
                <div className="px-muted">
                  Owns soul.md, SQLite memory records, and session recall. External plugins augment recall with guardian_wins.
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

        {proposals.length > 0 ? (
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

        {!mobileScopeNote ? (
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
}
