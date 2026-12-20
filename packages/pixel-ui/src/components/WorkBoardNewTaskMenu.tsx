import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  WorkBoardCreateMode,
  WorkBoardStatus,
  type WorkBoardTaskTypeItem,
} from "../types";
import { makeAlnumIdempotencyKey } from "../lib/idempotency";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface WorkBoardGoalOption {
  id: string;
  title: string;
  revision?: number;
}

async function sha256Hex(buffer: ArrayBuffer): Promise<string> {
  if (typeof crypto === "undefined" || !crypto.subtle) {
    throw new Error("SHA-256 hashing requires a secure browser context.");
  }
  const digest = await crypto.subtle.digest("SHA-256", buffer);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function parseStrictLine(raw: string): number | null {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed) || parsed < 1 || parsed > 65536) return null;
  return parsed;
}

export interface WorkBoardNewTaskMenuProps {
  bridge: SeraphHostBridge;
  goals: WorkBoardGoalOption[];
  onCreated: () => Promise<void> | void;
  onClose: () => void;
}

export function WorkBoardNewTaskMenu({
  bridge,
  goals,
  onCreated,
  onClose,
}: WorkBoardNewTaskMenuProps) {
  const [taskTypes, setTaskTypes] = useState<WorkBoardTaskTypeItem[]>([]);
  const [typesLoading, setTypesLoading] = useState(true);
  const [mode, setMode] = useState<WorkBoardCreateMode>(WorkBoardCreateMode.ResearchDossier);
  const [goalId, setGoalId] = useState(goals[0]?.id ?? "");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [question, setQuestion] = useState("");
  const [perspective, setPerspective] = useState("Key evidence and trade-offs");
  const [sourceUrl, setSourceUrl] = useState("");
  const [firstLine, setFirstLine] = useState("1");
  const [lastLine, setLastLine] = useState("200");
  const [egressAck, setEgressAck] = useState(false);
  const [pdfFile, setPdfFile] = useState<File | null>(null);
  const [csvFile, setCsvFile] = useState<File | null>(null);
  const [reservedPair, setReservedPair] = useState<{ artifactId: string; revision: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const submittingRef = useRef(false);
  const typesControllerRef = useRef<AbortController | null>(null);
  const keyCacheRef = useRef<Map<string, string>>(new Map());

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      typesControllerRef.current?.abort();
    };
  }, []);

  const getStableKey = (prefix: string, signature: string): string => {
    const cacheKey = `${prefix}:${signature}`;
    const existing = keyCacheRef.current.get(cacheKey);
    if (existing) return existing;
    const created = makeAlnumIdempotencyKey(prefix);
    keyCacheRef.current.set(cacheKey, created);
    return created;
  };

  const clearKey = (prefix: string, signature: string) => {
    keyCacheRef.current.delete(`${prefix}:${signature}`);
  };

  const selectedGoal = goals.find((g) => g.id === goalId) ?? goals[0] ?? null;

  const loadTaskTypes = useCallback(async () => {
    typesControllerRef.current?.abort();
    const controller = new AbortController();
    typesControllerRef.current = controller;
    setTypesLoading(true);
    try {
      const resp = await bridge.apiFetch("/api/work-board/task-types", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setError(`Could not load task types (HTTP ${resp.status}).`);
        return;
      }
      const data = (await resp.json()) as { task_types?: WorkBoardTaskTypeItem[] };
      if (mountedRef.current) {
        setTaskTypes(Array.isArray(data.task_types) ? data.task_types : []);
      }
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        setError("Could not load task types due to a network error.");
      }
    } finally {
      if (mountedRef.current) {
        setTypesLoading(false);
      }
    }
  }, [bridge]);

  useEffect(() => {
    void loadTaskTypes();
  }, [loadTaskTypes]);

  const activeTypeInfo = taskTypes.find((t) => t.id === mode);
  const typeUnavailable = activeTypeInfo?.available === false;

  const submitBoardOrGeneral = async () => {
    if (!selectedGoal || !title.trim()) return;
    const goalRev = selectedGoal.revision ?? 1;
    if (mode === WorkBoardCreateMode.GeneralTask) {
      if (!egressAck) {
        throw new Error("Confirm inference planning consent before creating a general task.");
      }
      const intent = body.trim() || title.trim();
      const sig = JSON.stringify([selectedGoal.id, goalRev, title.trim(), intent, egressAck]);
      const resp = await bridge.apiFetch("/api/work-board/general-tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          goal_revision: goalRev,
          idempotency_key: getStableKey("gen", sig),
          input: {
            schema_version: 1,
            goal_ref: selectedGoal.id,
            intent,
            requested_output: { type: "object", title: title.trim() },
            inference_egress_acknowledged: true,
          },
        }),
      });
      if (!resp.ok) {
        throw new Error(`Failed to create general task (HTTP ${resp.status}).`);
      }
      clearKey("gen", sig);
      return;
    }
    const sig = JSON.stringify([selectedGoal.id, goalRev, title.trim(), body.trim()]);
    const resp = await bridge.apiFetch("/api/work-board/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: title.trim(),
        body: body.trim(),
        goal_id: selectedGoal.id,
        goal_revision: goalRev,
        idempotency_key: getStableKey("board", sig),
      }),
    });
    if (!resp.ok) {
      throw new Error(`Failed to create board task (HTTP ${resp.status}).`);
    }
    clearKey("board", sig);
  };

  const submitResearchDossier = async () => {
    if (!selectedGoal || !title.trim() || !question.trim() || !sourceUrl.trim()) return;
    if (!egressAck) {
      throw new Error("Confirm source egress before launching a research dossier.");
    }
    const trimmedUrl = sourceUrl.trim();
    if (!trimmedUrl.startsWith("https://")) {
      throw new Error("Research source URL must use https://.");
    }
    const startLine = parseStrictLine(firstLine);
    const endLine = parseStrictLine(lastLine);
    if (startLine === null || endLine === null || endLine < startLine) {
      throw new Error("Provide valid line numbers between 1 and 65536 (first <= last).");
    }
    const goalRev = selectedGoal.revision ?? 1;
    const artSig = JSON.stringify([selectedGoal.id, goalRev, question.trim(), perspective.trim(), trimmedUrl, startLine, endLine]);
    const artifactResp = await bridge.apiFetch("/api/work-board/input-artifacts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        schema_version: 1,
        capability_id: "work.research-dossier.v1",
        goal_id: selectedGoal.id,
        goal_revision: goalRev,
        idempotency_key: getStableKey("resart", artSig),
        input: {
          schema_version: 1,
          question: question.trim(),
          perspectives: [
            {
              instruction: perspective.trim() || "Key evidence and trade-offs",
              source_slots: [0],
            },
          ],
          sources: [
            {
              kind: "public_https_text",
              url: trimmedUrl,
              first_line: startLine,
              last_line: endLine,
            },
          ],
          source_egress_acknowledged: true,
          no_learning: true,
        },
      }),
    });
    if (!artifactResp.ok) {
      throw new Error(`Failed to stage research input (HTTP ${artifactResp.status}).`);
    }
    const artifact = (await artifactResp.json()) as {
      artifact_id?: string;
      input_artifact_id?: string;
    };
    const artifactId = artifact.artifact_id ?? artifact.input_artifact_id;
    if (!artifactId) {
      throw new Error("Server did not return an artifact_id for the research dossier.");
    }
    clearKey("resart", artSig);
    const taskSig = JSON.stringify([artifactId, title.trim(), question.trim()]);
    const taskResp = await bridge.apiFetch("/api/work-board/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: title.trim(),
        body: question.trim(),
        goal_id: selectedGoal.id,
        goal_revision: goalRev,
        status: WorkBoardStatus.Todo,
        capability_id: "work.research-dossier.v1",
        input_artifact_id: artifactId,
        idempotency_key: getStableKey("restask", taskSig),
      }),
    });
    if (!taskResp.ok) {
      throw new Error(`Failed to create research dossier task (HTTP ${taskResp.status}).`);
    }
    clearKey("restask", taskSig);
  };

  const handleDiscardReservedPair = async () => {
    if (!reservedPair || submittingRef.current) return;
    submittingRef.current = true;
    setBusy(true);
    setError(null);
    try {
      let expectedRevision = reservedPair.revision;
      const getResp = await bridge.apiFetch(
        `/api/work-board/document-pairs/${encodeURIComponent(reservedPair.artifactId)}`,
        { cache: "no-store" },
      );
      if (getResp.ok) {
        const current = (await getResp.json()) as { revision?: number };
        if (typeof current.revision === "number") expectedRevision = current.revision;
      }
      const resp = await bridge.apiFetch(
        `/api/work-board/document-pairs/${encodeURIComponent(reservedPair.artifactId)}/discard`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ expected_revision: expectedRevision }),
        },
      );
      if (!resp.ok) {
        throw new Error(`Failed to discard reserved document pair (HTTP ${resp.status}).`);
      }
      if (mountedRef.current) {
        setReservedPair(null);
        setNotice("Reserved document pair discarded.");
      }
    } catch (exc) {
      if (mountedRef.current) {
        setError(exc instanceof Error ? exc.message : "Failed to discard document pair.");
      }
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) setBusy(false);
    }
  };

  const submitDocumentCompare = async () => {
    if (!selectedGoal || !title.trim() || !pdfFile || !csvFile) {
      throw new Error("Select both a PDF and CSV file before starting a comparison.");
    }
    if (pdfFile.size < 1 || pdfFile.size > 2 * 1024 * 1024) {
      throw new Error("PDF must be between 1 byte and 2 MiB.");
    }
    if (csvFile.size < 1 || csvFile.size > 1024 * 1024) {
      throw new Error("CSV must be between 1 byte and 1 MiB.");
    }
    const goalRev = selectedGoal.revision ?? 1;
    const [pdfBuf, csvBuf] = await Promise.all([pdfFile.arrayBuffer(), csvFile.arrayBuffer()]);
    const [pdfSha, csvSha] = await Promise.all([sha256Hex(pdfBuf), sha256Hex(csvBuf)]);
    const reserveSig = JSON.stringify([selectedGoal.id, goalRev, pdfSha, csvSha, pdfBuf.byteLength, csvBuf.byteLength]);
    const reserveResp = await bridge.apiFetch("/api/work-board/document-pairs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        schema_version: 1,
        operation: "compare-line-totals-by-sku",
        goal_id: selectedGoal.id,
        goal_revision: goalRev,
        idempotency_key: getStableKey("docpair", reserveSig),
        pdf: { size_bytes: pdfBuf.byteLength, sha256: pdfSha },
        csv: { size_bytes: csvBuf.byteLength, sha256: csvSha },
        no_learning: true,
      }),
    });
    if (!reserveResp.ok) {
      throw new Error(`Failed to reserve document pair (HTTP ${reserveResp.status}).`);
    }
    const reserved = (await reserveResp.json()) as {
      artifact_id?: string;
      revision?: number;
    };
    const artifactId = reserved.artifact_id;
    let rev = reserved.revision ?? 1;
    if (!artifactId) {
      throw new Error("Document pair reservation did not return artifact_id.");
    }
    if (mountedRef.current) {
      setReservedPair({ artifactId, revision: rev });
    }
    for (const [slot, buf] of [["pdf", pdfBuf], ["csv", csvBuf]] as const) {
      const uploadResp = await bridge.apiFetch(
        `/api/work-board/document-pairs/${encodeURIComponent(artifactId)}/sources/${slot}?expected_revision=${rev}`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/octet-stream" },
          body: buf,
        },
      );
      if (!uploadResp.ok) {
        throw new Error(`Failed to upload ${slot.toUpperCase()} source (HTTP ${uploadResp.status}). Discard the reserved pair to free quota.`);
      }
      const uploaded = (await uploadResp.json()) as { revision?: number };
      if (typeof uploaded.revision === "number") {
        rev = uploaded.revision;
        if (mountedRef.current) setReservedPair({ artifactId, revision: rev });
      }
    }
    const completeResp = await bridge.apiFetch(
      `/api/work-board/document-pairs/${encodeURIComponent(artifactId)}/complete`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expected_revision: rev }),
      },
    );
    if (!completeResp.ok) {
      throw new Error(`Failed to finalize document pair (HTTP ${completeResp.status}). Discard the reserved pair to free quota.`);
    }
    const taskSig = JSON.stringify([artifactId, title.trim(), body.trim()]);
    const taskResp = await bridge.apiFetch("/api/work-board/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: title.trim(),
        body: body.trim() || "Compare PDF and CSV line totals by SKU.",
        goal_id: selectedGoal.id,
        goal_revision: goalRev,
        status: WorkBoardStatus.Todo,
        capability_id: "work.document-compare.v1",
        input_artifact_id: artifactId,
        idempotency_key: getStableKey("doctask", taskSig),
      }),
    });
    if (!taskResp.ok) {
      throw new Error(`Failed to create document compare task (HTTP ${taskResp.status}).`);
    }
    clearKey("docpair", reserveSig);
    clearKey("doctask", taskSig);
    if (mountedRef.current) setReservedPair(null);
  };

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (submittingRef.current || typeUnavailable) return;
    submittingRef.current = true;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      if (mode === WorkBoardCreateMode.ResearchDossier) {
        await submitResearchDossier();
      } else if (mode === WorkBoardCreateMode.DocumentCompare) {
        await submitDocumentCompare();
      } else {
        await submitBoardOrGeneral();
      }
      if (mountedRef.current) {
        setTitle("");
        setBody("");
        setQuestion("");
        setSourceUrl("");
        setEgressAck(false);
        setPdfFile(null);
        setCsvFile(null);
        setNotice("Typed task created.");
      }
      await onCreated();
    } catch (exc) {
      if (mountedRef.current) {
        setError(exc instanceof Error ? exc.message : "Failed to create typed task.");
      }
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) setBusy(false);
    }
  };

  return (
    <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="workboard-new-task-menu">
      <div className="px-row-between">
        <h3 className="px-title">New Typed Task</h3>
        <PixelButton variant={ButtonVariant.Ghost} onClick={onClose}>
          <span>Close</span>
        </PixelButton>
      </div>
      {typesLoading ? (
        <div className="px-muted">Loading available task types...</div>
      ) : taskTypes.length > 0 ? (
        <div className="px-row-gap" style={{ flexWrap: "wrap" }} data-testid="workboard-task-type-list">
          {taskTypes.map((item) => (
            <span key={item.id} title={item.unavailable_reason ?? item.description}>
              <PixelBadge tone={item.available ? BadgeTone.Ready : BadgeTone.Off}>
                {item.label}: {item.available ? "ready" : "unavailable"}
              </PixelBadge>
            </span>
          ))}
        </div>
      ) : null}
      {typeUnavailable && activeTypeInfo?.unavailable_reason ? (
        <div className="px-muted" role="status">
          Unavailable: {activeTypeInfo.unavailable_reason}
        </div>
      ) : null}
      {error ? <div className="px-muted" role="alert">{error}</div> : null}
      {notice ? <div className="px-muted" role="status">{notice}</div> : null}
      {reservedPair ? (
        <div className="px-row-gap">
          <span className="px-muted">Reserved pair pending ({reservedPair.artifactId}, rev {reservedPair.revision}).</span>
          <PixelButton variant={ButtonVariant.Danger} disabled={busy} onClick={() => void handleDiscardReservedPair()}>
            <span>Discard Reserved Pair</span>
          </PixelButton>
        </div>
      ) : null}
      <form onSubmit={(e) => void handleSubmit(e)} className="px-editor-card">
        <div className="px-editor-grid">
          <label className="px-form-row">
            <span className="px-label">Task Type</span>
            <select
              className="px-select"
              aria-label="Typed Task Mode"
              value={mode}
              onChange={(e) => setMode(e.target.value as WorkBoardCreateMode)}
            >
              <option value={WorkBoardCreateMode.ResearchDossier}>Research Dossier</option>
              <option value={WorkBoardCreateMode.DocumentCompare}>Document Comparison (PDF + CSV)</option>
              <option value={WorkBoardCreateMode.GeneralTask}>General Planned Task</option>
              <option value={WorkBoardCreateMode.BoardTask}>Standard Board Task</option>
            </select>
          </label>
          <label className="px-form-row">
            <span className="px-label">Goal</span>
            <select
              className="px-select"
              aria-label="Typed Task Goal"
              value={selectedGoal?.id ?? ""}
              onChange={(e) => setGoalId(e.target.value)}
              disabled={goals.length === 0}
            >
              {goals.length === 0 ? (
                <option value="">No goals available</option>
              ) : (
                goals.map((g) => (
                  <option key={g.id} value={g.id}>{g.title}</option>
                ))
              )}
            </select>
          </label>
        </div>
        <label className="px-form-row">
          <span className="px-label">Title</span>
          <input
            className="px-input"
            aria-label="Typed Task Title"
            placeholder="Describe this task..."
            value={title}
            onChange={(e) => setTitle(e.target.value)}
          />
        </label>
        {mode === WorkBoardCreateMode.ResearchDossier ? (
          <>
            <label className="px-form-row">
              <span className="px-label">Research Question</span>
              <input
                className="px-input"
                aria-label="Research Question"
                placeholder="What should Seraph investigate?"
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
              />
            </label>
            <div className="px-editor-grid">
              <label className="px-form-row">
                <span className="px-label">Perspective</span>
                <input
                  className="px-input"
                  aria-label="Research Perspective"
                  value={perspective}
                  onChange={(e) => setPerspective(e.target.value)}
                />
              </label>
              <label className="px-form-row">
                <span className="px-label">Public HTTPS Source URL</span>
                <input
                  className="px-input"
                  aria-label="Research Source URL"
                  placeholder="https://example.org/source.txt"
                  value={sourceUrl}
                  onChange={(e) => setSourceUrl(e.target.value)}
                />
              </label>
            </div>
            <div className="px-editor-grid">
              <label className="px-form-row">
                <span className="px-label">First Line</span>
                <input
                  className="px-input"
                  aria-label="Source First Line"
                  value={firstLine}
                  onChange={(e) => setFirstLine(e.target.value)}
                />
              </label>
              <label className="px-form-row">
                <span className="px-label">Last Line</span>
                <input
                  className="px-input"
                  aria-label="Source Last Line"
                  value={lastLine}
                  onChange={(e) => setLastLine(e.target.value)}
                />
              </label>
            </div>
            <label className="px-row-gap" style={{ fontSize: "12px" }}>
              <input
                type="checkbox"
                aria-label="Acknowledge source egress"
                checked={egressAck}
                onChange={(e) => setEgressAck(e.target.checked)}
              />
              <span>I acknowledge selected source text will be sent to the configured model (no learning).</span>
            </label>
          </>
        ) : mode === WorkBoardCreateMode.DocumentCompare ? (
          <div className="px-editor-grid">
            <label className="px-form-row">
              <span className="px-label">PDF File (max 2 MiB)</span>
              <input
                type="file"
                accept="application/pdf,.pdf"
                aria-label="Comparison PDF File"
                onChange={(e) => setPdfFile(e.target.files?.[0] ?? null)}
              />
            </label>
            <label className="px-form-row">
              <span className="px-label">CSV File (max 1 MiB)</span>
              <input
                type="file"
                accept="text/csv,.csv"
                aria-label="Comparison CSV File"
                onChange={(e) => setCsvFile(e.target.files?.[0] ?? null)}
              />
            </label>
          </div>
        ) : (
          <>
            <label className="px-form-row">
              <span className="px-label">Instructions / Context</span>
              <input
                className="px-input"
                aria-label="Typed Task Instructions"
                placeholder="Context, constraints, or steps..."
                value={body}
                onChange={(e) => setBody(e.target.value)}
              />
            </label>
            {mode === WorkBoardCreateMode.GeneralTask ? (
              <label className="px-row-gap" style={{ fontSize: "12px" }}>
                <input
                  type="checkbox"
                  aria-label="Acknowledge inference egress"
                  checked={egressAck}
                  onChange={(e) => setEgressAck(e.target.checked)}
                />
                <span>Allow model inference planning for this task.</span>
              </label>
            ) : null}
          </>
        )}
        <div className="px-row-gap">
          <PixelButton
            type="submit"
            variant={ButtonVariant.Primary}
            disabled={busy || typeUnavailable || !selectedGoal || !title.trim()}
          >
            <PixelIcon name={PixelIconName.Plus} />
            <span>{busy ? "Creating..." : "Create Typed Task"}</span>
          </PixelButton>
        </div>
      </form>
    </PixelFrame>
  );
}
