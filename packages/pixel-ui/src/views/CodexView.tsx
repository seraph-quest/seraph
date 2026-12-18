import { useCallback, useEffect, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  type CoachJournalItem,
  type EndOfDayReportItem,
  type FactProposalItem,
  type MemoryRecordItem,
} from "../types";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "../components/primitives";

export interface CodexViewProps {
  bridge: SeraphHostBridge;
}

export function CodexView({ bridge }: CodexViewProps) {
  const [query, setQuery] = useState("");
  const [records, setRecords] = useState<MemoryRecordItem[]>([]);
  const [proposals, setProposals] = useState<FactProposalItem[]>([]);
  const [journal, setJournal] = useState<CoachJournalItem[]>([]);
  const [reports, setReports] = useState<EndOfDayReportItem[]>([]);
  const [selectedReport, setSelectedReport] = useState<EndOfDayReportItem | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadCodex = useCallback(async (searchQuery: string) => {
    setError(null);
    const qParam = searchQuery.trim() ? `&q=${encodeURIComponent(searchQuery.trim())}` : "";
    try {
      const [memResp, propResp, journalResp, reportResp] = await Promise.all([
        bridge.apiFetch(`/api/memory/records?limit=20${qParam}`, { cache: "no-store" }),
        bridge.apiFetch("/api/memory/fact-proposals?status=proposed&limit=20", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/records", { cache: "no-store" }),
        bridge.apiFetch("/api/reports/end-of-day?limit=10", { cache: "no-store" }),
      ]);
      if (memResp.ok) {
        const memData = (await memResp.json()) as { records?: MemoryRecordItem[] };
        setRecords(Array.isArray(memData.records) ? memData.records : []);
      }
      if (propResp.ok) {
        const propData: unknown = await propResp.json();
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
      if (journalResp.ok) {
        const jData: unknown = await journalResp.json();
        setJournal(Array.isArray(jData) ? (jData as CoachJournalItem[]) : []);
      }
      if (reportResp.ok) {
        const rData = (await reportResp.json()) as { items?: EndOfDayReportItem[] };
        setReports(Array.isArray(rData.items) ? rData.items : []);
      }
    } catch {
      setError("Could not refresh Codex memory and reports.");
    }
  }, [bridge]);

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

  return (
    <div className="px-panel-grid" data-testid="codex-view">
      <PixelFrame variant={FrameVariant.Gold} className="px-card">
        <div className="px-row-between">
          <h2 className="px-title">Canonical Memory</h2>
          <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadCodex(query)}>
            <PixelIcon name={PixelIconName.Refresh} />
            <span>Refresh</span>
          </PixelButton>
        </div>
        <div className="px-composer-row">
          <input
            type="search"
            className="px-input"
            aria-label="Filter memory records"
            placeholder="Filter memory records..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <PixelButton variant={ButtonVariant.Secondary} onClick={() => void loadCodex(query)}>
            <span>Search</span>
          </PixelButton>
        </div>
        {error ? <div className="px-muted">{error}</div> : null}
        {records.length === 0 ? (
          <div className="px-muted">No canonical memory records matched.</div>
        ) : (
          <ul className="px-list">
            {records.map((rec) => (
              <li key={rec.id} className="px-list-item">
                <div className="px-row-between">
                  <span className="px-label">{rec.kind}</span>
                  <PixelBadge tone={BadgeTone.Ready}>{rec.status}</PixelBadge>
                </div>
                <div>{rec.content}</div>
              </li>
            ))}
          </ul>
        )}
      </PixelFrame>

      <div className="px-sidebar-stack">
        <PixelFrame className="px-card">
          <h3 className="px-title">Fact Proposals ({proposals.length})</h3>
          {proposals.length === 0 ? (
            <div className="px-muted">No proposed facts waiting for review.</div>
          ) : (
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
          )}
        </PixelFrame>

        <PixelFrame className="px-card">
          <h3 className="px-title">End-of-Day Reports & Journal</h3>
          {reports.length === 0 ? (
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
          {journal.length > 0 ? (
            <div className="px-muted">
              Coach journal entries loaded: {journal.length}
            </div>
          ) : null}
        </PixelFrame>
      </div>
    </div>
  );
}
