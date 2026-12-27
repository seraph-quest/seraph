import { useCallback, useEffect, useRef, useState } from "react";
import { fetchBinaryViaBridge, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  ArtifactsDeskSection,
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  type BrowserCleanupCandidateItem,
  type BrowserInteractionJobItem,
  type DocumentBuildItem,
  type DocumentBuildOutputInfo,
  type ScreenArtifactAnalysisResponse,
  type ScreenArtifactItem,
} from "../types";
import { humanizeError } from "../lib/humanErrors";
import { CoEditedDocumentEditor } from "./CoEditedDocumentEditor";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

enum DocumentsDeskSubTab {
  Builds = "builds",
  CoEdit = "coedit",
}

export interface ArtifactsDeskTabProps {
  bridge: SeraphHostBridge;
  mobileLocked: boolean | null;
}

const ALLOWED_IMAGE_MIMES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
]);

function extractMime(raw: string | null): string {
  if (!raw) return "";
  return raw.split(";", 1)[0]?.trim().toLowerCase() ?? "";
}

function sanitizeDownloadFilename(raw: string, fallback: string): string {
  const cleaned = raw.replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^[._]+|_+$/g, "");
  if (!cleaned || cleaned === "." || cleaned === ".." || cleaned.length > 120) {
    return fallback;
  }
  return cleaned;
}

function extractFilenameFromDisposition(disposition: string | null, fallback: string): string {
  if (!disposition) return fallback;
  const match = /filename="?([^";\r\n]+)"?/i.exec(disposition);
  if (!match?.[1]) return fallback;
  return sanitizeDownloadFilename(match[1], fallback);
}

async function readErrorDetail(resp: Response, fallback: string): Promise<string> {
  try {
    const payload = (await resp.json()) as { detail?: unknown };
    if (typeof payload.detail === "string" && payload.detail.trim()) {
      return humanizeError(payload.detail, resp.status).summary;
    }
    if (payload.detail && typeof payload.detail === "object") {
      const obj = payload.detail as { code?: unknown; recovery?: unknown; message?: unknown };
      const text =
        (typeof obj.message === "string" && obj.message.trim())
        || (typeof obj.code === "string" && obj.code.trim())
        || fallback;
      return humanizeError(text, resp.status).summary;
    }
  } catch {
    // Non-JSON error body; fall through.
  }
  return `${fallback} (HTTP ${resp.status}).`;
}

function buildStateTone(state: string): BadgeTone {
  switch (state.toLowerCase()) {
    case "completed":
      return BadgeTone.Ready;
    case "reserved":
    case "staged":
    case "bound":
    case "rendering":
    case "reaping":
      return BadgeTone.Working;
    case "degraded":
    case "unknown":
      return BadgeTone.NeedsYou;
    case "cleanup_tombstone":
    case "deleted":
      return BadgeTone.Off;
    default:
      return BadgeTone.NeedsYou;
  }
}

function browserStatusTone(status: string): BadgeTone {
  switch (status.toLowerCase()) {
    case "running":
    case "queued":
      return BadgeTone.Working;
    case "completed":
    case "closed":
      return BadgeTone.Ready;
    case "blocked":
    case "failed":
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

export function ArtifactsDeskTab({ bridge, mobileLocked }: ArtifactsDeskTabProps) {
  const [section, setSection] = useState<ArtifactsDeskSection>(ArtifactsDeskSection.Screen);
  const [documentsSubTab, setDocumentsSubTab] = useState<DocumentsDeskSubTab>(DocumentsDeskSubTab.Builds);
  const [loading, setLoading] = useState(false);

  const [screenArtifacts, setScreenArtifacts] = useState<ScreenArtifactItem[]>([]);
  const [screenError, setScreenError] = useState<string | null>(null);
  const [screenBusyId, setScreenBusyId] = useState<string | null>(null);
  const [screenMessage, setScreenMessage] = useState<string | null>(null);
  const [selectedObservationId, setSelectedObservationId] = useState<string | null>(null);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewAnalysis, setPreviewAnalysis] = useState<ScreenArtifactAnalysisResponse | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);

  const [builds, setBuilds] = useState<DocumentBuildItem[]>([]);
  const [buildsError, setBuildsError] = useState<string | null>(null);
  const [buildBusyId, setBuildBusyId] = useState<string | null>(null);
  const [buildMessage, setBuildMessage] = useState<string | null>(null);
  const [selectedBuildId, setSelectedBuildId] = useState<string | null>(null);
  const [buildPreview, setBuildPreview] = useState<Record<string, unknown> | null>(null);
  const [buildOutputs, setBuildOutputs] = useState<DocumentBuildOutputInfo | null>(null);

  const [browserJobs, setBrowserJobs] = useState<BrowserInteractionJobItem[]>([]);
  const [cleanupCandidates, setCleanupCandidates] = useState<BrowserCleanupCandidateItem[]>([]);
  const [browserError, setBrowserError] = useState<string | null>(null);
  const [browserBusyId, setBrowserBusyId] = useState<string | null>(null);
  const [browserMessage, setBrowserMessage] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const previewSeqRef = useRef(0);
  const inspectSeqRef = useRef(0);
  const previewBlobUrlRef = useRef<string | null>(null);

  const revokePreviewUrl = useCallback(() => {
    if (previewBlobUrlRef.current) {
      URL.revokeObjectURL(previewBlobUrlRef.current);
      previewBlobUrlRef.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
      previewSeqRef.current += 1;
      inspectSeqRef.current += 1;
      revokePreviewUrl();
    };
  }, [revokePreviewUrl]);

  const loadAll = useCallback(async (options?: { preserveErrors?: boolean }) => {
    if (mobileLocked !== false) return;
    const seq = ++loadSeqRef.current;
    const isCurrent = () => mountedRef.current && loadSeqRef.current === seq;
    setLoading(true);
    if (!options?.preserveErrors) {
      setScreenError(null);
      setBuildsError(null);
      setBrowserError(null);
    }

    const results = await Promise.allSettled([
      bridge.apiFetch("/api/observer/screen-artifacts?limit=20", { cache: "no-store" }),
      bridge.apiFetch("/api/documents/builds?limit=20", { cache: "no-store" }),
      bridge.apiFetch("/api/capabilities/browser-interactions/jobs", { cache: "no-store" }),
      bridge.apiFetch("/api/capabilities/browser-interactions/jobs/cleanup-candidates", { cache: "no-store" }),
    ]);
    if (!isCurrent()) return;

    const [screenRes, buildRes, jobsRes, cleanupRes] = results;

    // 1. Screen artifacts
    if (screenRes.status === "fulfilled") {
      if (screenRes.value.ok) {
        try {
          const data: unknown = await screenRes.value.json();
          const items =
            data && typeof data === "object" && Array.isArray((data as { items?: unknown }).items)
              ? ((data as { items: ScreenArtifactItem[] }).items)
              : null;
          if (items === null) {
            if (isCurrent()) setScreenError("Unexpected screen artifacts response format.");
          } else if (isCurrent()) {
            setScreenArtifacts(items);
            if (!options?.preserveErrors) setScreenError(null);
          }
        } catch {
          if (isCurrent()) setScreenError("Could not parse screen artifacts response.");
        }
      } else {
        const msg = await readErrorDetail(screenRes.value, "Could not load screen artifacts");
        if (isCurrent()) setScreenError(msg);
      }
    } else if (isCurrent()) {
      setScreenError(humanizeError(String(screenRes.reason)).summary);
    }

    // 2. Document builds
    if (buildRes.status === "fulfilled") {
      if (buildRes.value.ok) {
        try {
          const data: unknown = await buildRes.value.json();
          const list =
            data && typeof data === "object" && Array.isArray((data as { builds?: unknown }).builds)
              ? ((data as { builds: DocumentBuildItem[] }).builds)
              : null;
          if (list === null) {
            if (isCurrent()) setBuildsError("Unexpected document builds response format.");
          } else if (isCurrent()) {
            setBuilds(list);
            if (!options?.preserveErrors) setBuildsError(null);
          }
        } catch {
          if (isCurrent()) setBuildsError("Could not parse document builds response.");
        }
      } else {
        const msg = await readErrorDetail(buildRes.value, "Could not load document builds");
        if (isCurrent()) setBuildsError(msg);
      }
    } else if (isCurrent()) {
      setBuildsError(humanizeError(String(buildRes.reason)).summary);
    }

    // 3. Browser interaction jobs & cleanup candidates
    let nextBrowserErr: string | null = null;
    if (jobsRes.status === "fulfilled") {
      if (jobsRes.value.ok) {
        try {
          const data: unknown = await jobsRes.value.json();
          const list =
            data && typeof data === "object" && Array.isArray((data as { jobs?: unknown }).jobs)
              ? ((data as { jobs: BrowserInteractionJobItem[] }).jobs)
              : null;
          if (list === null) {
            nextBrowserErr = "Unexpected browser jobs response format.";
          } else if (isCurrent()) {
            setBrowserJobs(list);
          }
        } catch {
          nextBrowserErr = "Could not parse browser jobs response.";
        }
      } else {
        nextBrowserErr = await readErrorDetail(jobsRes.value, "Could not load browser jobs");
      }
    } else {
      nextBrowserErr = humanizeError(String(jobsRes.reason)).summary;
    }

    if (cleanupRes.status === "fulfilled" && cleanupRes.value.ok) {
      try {
        const data: unknown = await cleanupRes.value.json();
        const rawList =
          Array.isArray(data)
            ? data
            : data && typeof data === "object" && Array.isArray((data as { candidates?: unknown }).candidates)
              ? (data as { candidates: BrowserCleanupCandidateItem[] }).candidates
              : data && typeof data === "object" && Array.isArray((data as { jobs?: unknown }).jobs)
                ? (data as { jobs: BrowserCleanupCandidateItem[] }).jobs
                : [];
        if (isCurrent()) setCleanupCandidates(rawList as BrowserCleanupCandidateItem[]);
      } catch {
        if (isCurrent()) setCleanupCandidates([]);
        if (!nextBrowserErr) nextBrowserErr = "Could not parse cleanup candidates response.";
      }
    } else if (cleanupRes.status === "fulfilled") {
      if (isCurrent()) setCleanupCandidates([]);
      if (!nextBrowserErr && cleanupRes.value.status !== 404) {
        nextBrowserErr = await readErrorDetail(cleanupRes.value, "Could not load cleanup candidates");
      }
    } else {
      if (isCurrent()) setCleanupCandidates([]);
      if (!nextBrowserErr) nextBrowserErr = humanizeError(String(cleanupRes.reason)).summary;
    }

    if (isCurrent()) {
      if (nextBrowserErr) {
        setBrowserError(nextBrowserErr);
      } else if (!options?.preserveErrors) {
        setBrowserError(null);
      }
      setLoading(false);
    }
  }, [bridge, mobileLocked]);

  useEffect(() => {
    if (mobileLocked === false) {
      void loadAll();
    }
  }, [mobileLocked, loadAll]);

  const handlePreviewScreenArtifact = async (item: ScreenArtifactItem) => {
    const seq = ++previewSeqRef.current;
    const isCurrent = () => mountedRef.current && previewSeqRef.current === seq;
    setSelectedObservationId(item.observation_id);
    setPreviewError(null);
    setPreviewAnalysis(null);
    revokePreviewUrl();
    setPreviewUrl(null);
    setScreenBusyId(item.observation_id);

    try {
      const [imgRes, analysisRes] = await Promise.allSettled([
        item.artifacts.image_available === false
          ? Promise.resolve(null)
          : fetchBinaryViaBridge(bridge, item.artifacts.image_url, { cache: "no-store" }),
        bridge.apiFetch(item.artifacts.analysis_url, { cache: "no-store" }),
      ]);
      if (!isCurrent()) return;

      if (imgRes.status === "fulfilled" && imgRes.value !== null) {
        if (imgRes.value.ok) {
          const mime = extractMime(imgRes.value.headers.get("Content-Type"));
          if (!ALLOWED_IMAGE_MIMES.has(mime)) {
            setPreviewError(`Blocked unsupported preview image type: ${mime || "unknown"}.`);
          } else {
            const blob = await imgRes.value.blob();
            if (!isCurrent()) return;
            const url = URL.createObjectURL(blob);
            previewBlobUrlRef.current = url;
            setPreviewUrl(url);
          }
        } else {
          setPreviewError(await readErrorDetail(imgRes.value, "Could not load screenshot preview"));
        }
      } else if (imgRes.status === "rejected") {
        setPreviewError(
          imgRes.reason instanceof Error
            ? imgRes.reason.message
            : "Could not load screen artifact preview.",
        );
      }

      if (analysisRes.status === "fulfilled" && analysisRes.value.ok) {
        try {
          const parsed = (await analysisRes.value.json()) as ScreenArtifactAnalysisResponse;
          if (isCurrent()) setPreviewAnalysis(parsed);
        } catch {
          if (isCurrent()) setPreviewError((prev) => prev ?? "Could not parse artifact analysis.");
        }
      }
    } catch (err) {
      if (isCurrent()) {
        setPreviewError(err instanceof Error ? err.message : "Could not load screen artifact preview.");
      }
    } finally {
      if (isCurrent()) setScreenBusyId(null);
    }
  };

  const handleReanalyze = async (item: ScreenArtifactItem) => {
    setScreenBusyId(item.observation_id);
    setScreenMessage(null);
    setScreenError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/observer/screen-artifacts/${encodeURIComponent(item.observation_id)}/reanalyze`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reanalysis_reason: "Operator requested reanalysis from Artifacts Desk" }),
        },
      );
      if (!resp.ok) {
        setScreenError(await readErrorDetail(resp, "Reanalyze failed"));
        return;
      }
      const data = (await resp.json().catch(() => null)) as {
        analysis?: { semantic_status?: string; semantic_error?: string | null } | null;
      } | null;
      const status = String(data?.analysis?.semantic_status ?? "").toLowerCase();
      if (status === "failed" || status === "blocked" || status === "needs_reanalysis") {
        const detail = data?.analysis?.semantic_error?.trim();
        setScreenError(
          detail
            ? `Reanalysis ${status}: ${humanizeError(detail).summary}`
            : `Reanalysis did not complete (${status}).`,
        );
        await loadAll({ preserveErrors: true });
        return;
      }
      setScreenMessage("Screen artifact reanalysis completed.");
      await loadAll({ preserveErrors: true });
    } catch {
      setScreenError("Could not reanalyze screen artifact.");
    } finally {
      if (mountedRef.current) setScreenBusyId(null);
    }
  };

  const handleScanFolder = async () => {
    setScreenBusyId("scan-folder");
    setScreenMessage(null);
    setScreenError(null);
    try {
      const resp = await bridge.apiFetch("/api/observer/screenshot-folder/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ limit: 50 }),
      });
      if (!resp.ok) {
        setScreenError(await readErrorDetail(resp, "Screenshot folder scan failed"));
        return;
      }
      const data = (await resp.json().catch(() => ({}))) as {
        scanned?: number;
        ingested?: number;
      };
      setScreenMessage(
        `Scanned ${data.scanned ?? 0} image(s); ingested ${data.ingested ?? 0} new artifact(s).`,
      );
      await loadAll({ preserveErrors: true });
    } catch {
      setScreenError("Could not scan screenshot folder.");
    } finally {
      if (mountedRef.current) setScreenBusyId(null);
    }
  };

  const handleInspectBuild = async (build: DocumentBuildItem) => {
    const seq = ++inspectSeqRef.current;
    const isCurrent = () => mountedRef.current && inspectSeqRef.current === seq;
    setBuildBusyId(build.build_id);
    setBuildMessage(null);
    setBuildsError(null);
    setSelectedBuildId(build.build_id);
    setBuildPreview(null);
    setBuildOutputs(null);
    try {
      const [prevRes, outRes] = await Promise.allSettled([
        bridge.apiFetch(`/api/documents/builds/${encodeURIComponent(build.build_id)}/preview`, {
          cache: "no-store",
        }),
        bridge.apiFetch(`/api/documents/builds/${encodeURIComponent(build.build_id)}/outputs`, {
          cache: "no-store",
        }),
      ]);
      if (!isCurrent()) return;
      if (prevRes.status === "fulfilled" && prevRes.value.ok) {
        const parsed = (await prevRes.value.json().catch(() => null)) as Record<string, unknown> | null;
        if (parsed && isCurrent()) setBuildPreview(parsed);
      } else if (prevRes.status === "fulfilled" && isCurrent()) {
        setBuildsError(await readErrorDetail(prevRes.value, "Could not preview document build"));
      }
      if (outRes.status === "fulfilled" && outRes.value.ok) {
        const parsed = (await outRes.value.json().catch(() => null)) as DocumentBuildOutputInfo | null;
        if (parsed && isCurrent()) setBuildOutputs(parsed);
      }
    } catch {
      if (isCurrent()) setBuildsError("Could not inspect document build.");
    } finally {
      if (isCurrent()) setBuildBusyId(null);
    }
  };

  const handleDownloadBuildOutput = async (build: DocumentBuildItem, slot: "pdf" | "editable") => {
    setBuildBusyId(`${build.build_id}:${slot}`);
    setBuildMessage(null);
    setBuildsError(null);
    try {
      const resp = await fetchBinaryViaBridge(
        bridge,
        `/api/documents/builds/${encodeURIComponent(build.build_id)}/outputs/${slot}`,
        { cache: "no-store" },
      );
      if (!resp.ok) {
        setBuildsError(await readErrorDetail(resp, `Could not download ${slot} output`));
        return;
      }
      const fallbackName = slot === "pdf" ? `${build.build_id}.pdf` : `${build.build_id}-editable`;
      const filename = extractFilenameFromDisposition(
        resp.headers.get("Content-Disposition"),
        fallbackName,
      );
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        link.rel = "noopener";
        document.body.appendChild(link);
        link.click();
        link.remove();
      } finally {
        URL.revokeObjectURL(url);
      }
      setBuildMessage(`Downloaded ${filename}.`);
    } catch (err) {
      setBuildsError(err instanceof Error ? err.message : `Could not download ${slot} output.`);
    } finally {
      if (mountedRef.current) setBuildBusyId(null);
    }
  };

  const handleCloseBrowserJob = async (job: BrowserInteractionJobItem) => {
    setBrowserBusyId(job.job_id);
    setBrowserMessage(null);
    setBrowserError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/capabilities/browser-interactions/jobs/${encodeURIComponent(job.job_id)}/close`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            expected_revision: job.revision,
            fencing_token: job.fencing_token,
          }),
        },
      );
      if (!resp.ok) {
        setBrowserError(await readErrorDetail(resp, "Could not close browser job"));
        return;
      }
      setBrowserMessage(`Closed browser job ${job.job_id}.`);
      await loadAll({ preserveErrors: true });
    } catch {
      setBrowserError("Could not close browser job.");
    } finally {
      if (mountedRef.current) setBrowserBusyId(null);
    }
  };

  const handleCleanupBrowserJob = async (jobId: string) => {
    setBrowserBusyId(`cleanup:${jobId}`);
    setBrowserMessage(null);
    setBrowserError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/capabilities/browser-interactions/jobs/${encodeURIComponent(jobId)}/cleanup`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ cleanup_ack: true }),
        },
      );
      if (!resp.ok) {
        setBrowserError(await readErrorDetail(resp, "Browser cleanup reconciliation failed"));
        return;
      }
      setBrowserMessage(`Reconciled cleanup for ${jobId}.`);
      await loadAll({ preserveErrors: true });
    } catch {
      setBrowserError("Could not reconcile browser job cleanup.");
    } finally {
      if (mountedRef.current) setBrowserBusyId(null);
    }
  };

  if (mobileLocked === null) {
    return (
      <PixelFrame className="px-card" data-testid="artifacts-desk-loading">
        <div className="px-muted">Checking device access...</div>
      </PixelFrame>
    );
  }

  if (mobileLocked) {
    return (
      <PixelFrame className="px-card" data-testid="artifacts-desk-mobile-locked">
        <div className="px-muted">
          Screen artifacts, private document builds, and browser job controls are available on desktop/web only.
        </div>
      </PixelFrame>
    );
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "12px" }} data-testid="artifacts-desk-tab">
      <div className="px-row-between">
        <div className="px-row-gap" role="tablist" aria-label="Artifacts Desk Sections">
          <PixelButton
            variant={section === ArtifactsDeskSection.Screen ? ButtonVariant.Primary : ButtonVariant.Ghost}
            role="tab"
            aria-selected={section === ArtifactsDeskSection.Screen}
            onClick={() => setSection(ArtifactsDeskSection.Screen)}
          >
            <span>Screen Artifacts ({screenArtifacts.length})</span>
          </PixelButton>
          <PixelButton
            variant={section === ArtifactsDeskSection.Documents ? ButtonVariant.Primary : ButtonVariant.Ghost}
            role="tab"
            aria-selected={section === ArtifactsDeskSection.Documents}
            onClick={() => setSection(ArtifactsDeskSection.Documents)}
          >
            <span>Document Builds ({builds.length})</span>
          </PixelButton>
          <PixelButton
            variant={section === ArtifactsDeskSection.Browser ? ButtonVariant.Primary : ButtonVariant.Ghost}
            role="tab"
            aria-selected={section === ArtifactsDeskSection.Browser}
            onClick={() => setSection(ArtifactsDeskSection.Browser)}
          >
            <span>Browser Jobs ({browserJobs.length})</span>
          </PixelButton>
        </div>
        <PixelButton variant={ButtonVariant.Ghost} disabled={loading} onClick={() => void loadAll()}>
          <PixelIcon name={PixelIconName.Refresh} />
          <span>Refresh</span>
        </PixelButton>
      </div>

      {section === ArtifactsDeskSection.Screen ? (
        <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="screen-artifacts-panel">
          <div className="px-row-between">
            <h2 className="px-title">Screen Artifacts</h2>
            <PixelButton
              variant={ButtonVariant.Secondary}
              disabled={screenBusyId === "scan-folder"}
              onClick={() => void handleScanFolder()}
            >
              <span>Scan Folder</span>
            </PixelButton>
          </div>
          {screenError ? (
            <div className="px-muted" role="alert" data-testid="screen-artifacts-error">
              {screenError}
            </div>
          ) : null}
          {screenMessage ? <div className="px-muted">{screenMessage}</div> : null}
          {screenArtifacts.length === 0 ? (
            <div className="px-muted">No preserved screen artifacts recorded yet.</div>
          ) : (
            <ul className="px-list">
              {screenArtifacts.map((item) => {
                const isFolder = item.artifacts.provider === "screenshot_folder";
                return (
                  <li key={item.observation_id} className="px-list-item">
                    <div className="px-row-between">
                      <strong>{item.window_title || item.app || item.observation_id}</strong>
                      <div className="px-row-gap">
                        <PixelBadge tone={item.artifacts.image_available === false ? BadgeTone.Off : BadgeTone.Ready}>
                          {item.artifacts.provider || "capture"}
                        </PixelBadge>
                      </div>
                    </div>
                    {item.summary ? <div className="px-muted">{item.summary}</div> : null}
                    <div className="px-row-gap">
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={screenBusyId === item.observation_id}
                        onClick={() => void handlePreviewScreenArtifact(item)}
                      >
                        <span>Preview</span>
                      </PixelButton>
                      {isFolder ? (
                        <PixelButton
                          variant={ButtonVariant.Ghost}
                          disabled={screenBusyId === item.observation_id}
                          onClick={() => void handleReanalyze(item)}
                        >
                          <span>Reanalyze</span>
                        </PixelButton>
                      ) : null}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}

          {selectedObservationId ? (
            <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="screen-artifact-preview">
              <div className="px-row-between">
                <span className="px-label">Preview: {selectedObservationId}</span>
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => {
                    previewSeqRef.current += 1;
                    setScreenBusyId((cur) => (cur === selectedObservationId ? null : cur));
                    revokePreviewUrl();
                    setPreviewUrl(null);
                    setPreviewAnalysis(null);
                    setPreviewError(null);
                    setSelectedObservationId(null);
                  }}
                >
                  <PixelIcon name={PixelIconName.Close} />
                </PixelButton>
              </div>
              {previewError ? <div className="px-muted" role="alert">{previewError}</div> : null}
              {previewUrl ? (
                <img
                  src={previewUrl}
                  alt={`Screen artifact ${selectedObservationId}`}
                  style={{ maxWidth: "100%", maxHeight: "360px", objectFit: "contain" }}
                />
              ) : null}
              {previewAnalysis ? (
                <pre className="px-msg-body">{JSON.stringify(previewAnalysis, null, 2)}</pre>
              ) : null}
            </PixelFrame>
          ) : null}
        </PixelFrame>
      ) : null}

      {section === ArtifactsDeskSection.Documents ? (
        <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
          <div className="px-row-gap" role="tablist" aria-label="Documents Sub-Sections">
            <PixelButton
              variant={documentsSubTab === DocumentsDeskSubTab.Builds ? ButtonVariant.Secondary : ButtonVariant.Ghost}
              role="tab"
              aria-selected={documentsSubTab === DocumentsDeskSubTab.Builds}
              onClick={() => setDocumentsSubTab(DocumentsDeskSubTab.Builds)}
            >
              <span>Builds</span>
            </PixelButton>
            <PixelButton
              variant={documentsSubTab === DocumentsDeskSubTab.CoEdit ? ButtonVariant.Secondary : ButtonVariant.Ghost}
              role="tab"
              aria-selected={documentsSubTab === DocumentsDeskSubTab.CoEdit}
              onClick={() => setDocumentsSubTab(DocumentsDeskSubTab.CoEdit)}
            >
              <span>Co-Edited Documents</span>
            </PixelButton>
          </div>
          {documentsSubTab === DocumentsDeskSubTab.CoEdit ? (
            <CoEditedDocumentEditor bridge={bridge} />
          ) : (
        <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="document-builds-panel">
          <h2 className="px-title">Document Builds</h2>
          {buildsError ? (
            <div className="px-muted" role="alert" data-testid="document-builds-error">
              {buildsError}
            </div>
          ) : null}
          {buildMessage ? <div className="px-muted">{buildMessage}</div> : null}
          {builds.length === 0 ? (
            <div className="px-muted">No private document builds found.</div>
          ) : (
            <ul className="px-list">
              {builds.map((build) => (
                <li key={build.build_id} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{build.build_ref || build.build_id}</strong>
                    <div className="px-row-gap">
                      <PixelBadge tone={buildStateTone(String(build.state))}>
                        {String(build.state)}
                      </PixelBadge>
                      <PixelBadge tone={BadgeTone.Off}>rev {build.revision}</PixelBadge>
                    </div>
                  </div>
                  <div className="px-muted">
                    Goal: {build.goal_id}
                    {build.task_id ? ` · Task: ${build.task_id}` : ""}
                    {build.reason_code ? ` · ${build.reason_code}` : ""}
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={buildBusyId === build.build_id}
                      onClick={() => void handleInspectBuild(build)}
                    >
                      <span>Inspect</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={buildBusyId === `${build.build_id}:pdf`}
                      onClick={() => void handleDownloadBuildOutput(build, "pdf")}
                    >
                      <span>Download PDF</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Ghost}
                      disabled={buildBusyId === `${build.build_id}:editable`}
                      onClick={() => void handleDownloadBuildOutput(build, "editable")}
                    >
                      <span>Export Editable</span>
                    </PixelButton>
                  </div>
                </li>
              ))}
            </ul>
          )}

          {selectedBuildId ? (
            <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="document-build-detail">
              <div className="px-row-between">
                <span className="px-label">Build Detail: {selectedBuildId}</span>
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => {
                    inspectSeqRef.current += 1;
                    setBuildBusyId((cur) => (cur === selectedBuildId ? null : cur));
                    setBuildPreview(null);
                    setBuildOutputs(null);
                    setSelectedBuildId(null);
                  }}
                >
                  <PixelIcon name={PixelIconName.Close} />
                </PixelButton>
              </div>
              {buildPreview ? (
                <pre className="px-msg-body">{JSON.stringify(buildPreview, null, 2)}</pre>
              ) : null}
              {buildOutputs ? (
                <pre className="px-msg-body">{JSON.stringify(buildOutputs, null, 2)}</pre>
              ) : null}
            </PixelFrame>
          ) : null}
        </PixelFrame>
          )}
        </div>
      ) : null}

      {section === ArtifactsDeskSection.Browser ? (
        <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="browser-jobs-panel">
          <h2 className="px-title">Browser Interaction Jobs</h2>
          {browserError ? (
            <div className="px-muted" role="alert" data-testid="browser-jobs-error">
              {browserError}
            </div>
          ) : null}
          {browserMessage ? <div className="px-muted">{browserMessage}</div> : null}
          {browserJobs.length === 0 ? (
            <div className="px-muted">No browser interaction jobs recorded.</div>
          ) : (
            <ul className="px-list">
              {browserJobs.map((job) => (
                <li key={job.job_id} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{job.job_id}</strong>
                    <div className="px-row-gap">
                      <PixelBadge tone={browserStatusTone(String(job.status))}>
                        {String(job.status)}
                      </PixelBadge>
                      {job.live ? <PixelBadge tone={BadgeTone.Working}>Live</PixelBadge> : null}
                    </div>
                  </div>
                  {job.blocked_reason || job.recovery ? (
                    <div className="px-muted">
                      {job.blocked_reason || ""}
                      {job.blocked_reason && job.recovery ? " · " : ""}
                      {job.recovery || ""}
                    </div>
                  ) : null}
                  <div className="px-row-gap">
                    {job.live ? (
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={browserBusyId === job.job_id}
                        onClick={() => void handleCloseBrowserJob(job)}
                      >
                        <span>Close</span>
                      </PixelButton>
                    ) : null}
                    <PixelButton
                      variant={ButtonVariant.Ghost}
                      disabled={browserBusyId === `cleanup:${job.job_id}`}
                      onClick={() => void handleCleanupBrowserJob(job.job_id)}
                    >
                      <span>Reconcile Cleanup</span>
                    </PixelButton>
                  </div>
                </li>
              ))}
            </ul>
          )}

          {cleanupCandidates.length > 0 ? (
            <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="browser-cleanup-candidates">
              <div className="px-label">Cleanup Candidates ({cleanupCandidates.length})</div>
              <ul className="px-list">
                {cleanupCandidates.map((cand) => (
                  <li key={cand.job_id} className="px-list-item">
                    <div className="px-row-between">
                      <span>{cand.job_id}</span>
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={browserBusyId === `cleanup:${cand.job_id}`}
                        onClick={() => void handleCleanupBrowserJob(cand.job_id)}
                      >
                        <span>Cleanup</span>
                      </PixelButton>
                    </div>
                  </li>
                ))}
              </ul>
            </PixelFrame>
          ) : null}
        </PixelFrame>
      ) : null}
    </div>
  );
}
