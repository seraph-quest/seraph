import { useCallback, useEffect, useRef, useState } from "react";
import { type SeraphHostBridge } from "../runtime/hostBridge";
import { BadgeTone, ButtonVariant, FrameVariant, PixelIconName } from "../types";
import { humanizeError } from "../lib/humanErrors";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export enum CoEditAuthorKind {
  Operator = "operator",
  Seraph = "seraph",
}

export enum CoEditProposalStatus {
  Pending = "pending",
  Accepted = "accepted",
  Rejected = "rejected",
}

export interface DocumentRevisionItem {
  revision: number;
  author: CoEditAuthorKind;
  created_at: string;
  markdown_body: string;
  note: string;
  reverted_from_revision?: number | null;
  proposal_id?: string | null;
  content_sha256: string;
}

export interface DocumentProposalItem {
  proposal_id: string;
  section_heading: string;
  base_revision: number;
  base_section_body: string;
  proposed_body: string;
  rationale: string;
  source_ref: string;
  author: CoEditAuthorKind;
  status: CoEditProposalStatus;
  created_at: string;
  decided_at?: string | null;
  applied_revision?: number | null;
}

export interface CoEditedDocumentSummary {
  doc_id: string;
  title: string;
  goal_id?: string | null;
  task_id?: string | null;
  current_revision: number;
  pending_proposal_count: number;
  created_at: string;
  updated_at: string;
}

export interface CoEditedDocument {
  schema_version: number;
  doc_id: string;
  owner_principal_id: string;
  title: string;
  goal_id?: string | null;
  task_id?: string | null;
  current_revision: number;
  markdown_body: string;
  sections: Array<{ heading: string; body: string }>;
  revisions: DocumentRevisionItem[];
  proposals: DocumentProposalItem[];
  created_at: string;
  updated_at: string;
}

export interface CoEditedDocumentEditorProps {
  bridge: SeraphHostBridge;
}

interface ConflictInfo {
  message: string;
  currentRevision?: number;
  expectedRevision?: number;
}

function sanitizeFilename(raw: string, fallback: string): string {
  const cleaned = raw.replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^[._]+|_+$/g, "");
  if (!cleaned || cleaned === "." || cleaned === ".." || cleaned.length > 120) {
    return fallback;
  }
  return cleaned;
}

function filenameFromDisposition(disposition: string | null, fallback: string): string {
  if (!disposition) return fallback;
  const match = /filename="?([^";\r\n]+)"?/i.exec(disposition);
  if (!match?.[1]) return fallback;
  return sanitizeFilename(match[1], fallback);
}

function authorTone(author: string): BadgeTone {
  return author === CoEditAuthorKind.Seraph ? BadgeTone.Working : BadgeTone.Ready;
}

function proposalTone(status: string): BadgeTone {
  if (status === CoEditProposalStatus.Accepted) return BadgeTone.Ready;
  if (status === CoEditProposalStatus.Rejected) return BadgeTone.Off;
  return BadgeTone.NeedsYou;
}

function formatDiffLines(beforeText: string, afterText: string): string[] {
  const lines: string[] = [];
  const beforeLines = beforeText.trim() ? beforeText.split("\n") : [];
  const afterLines = afterText.trim() ? afterText.split("\n") : [];
  for (const line of beforeLines) {
    lines.push(`- ${line}`);
  }
  for (const line of afterLines) {
    lines.push(`+ ${line}`);
  }
  return lines;
}

async function parseErrorResponse(
  resp: Response,
  fallback: string,
): Promise<{ message: string; code?: string; currentRevision?: number; expectedRevision?: number }> {
  try {
    const payload = (await resp.json()) as {
      detail?: {
        code?: unknown;
        message?: unknown;
        current_revision?: unknown;
        expected_revision?: unknown;
      } | string;
    };
    if (typeof payload.detail === "string" && payload.detail.trim()) {
      return { message: humanizeError(payload.detail, resp.status).summary };
    }
    if (payload.detail && typeof payload.detail === "object") {
      const code = typeof payload.detail.code === "string" ? payload.detail.code : undefined;
      const rawMessage =
        (typeof payload.detail.message === "string" && payload.detail.message.trim())
        || code
        || fallback;
      return {
        code,
        message: code === "coedit_revision_conflict" ? rawMessage : humanizeError(rawMessage, resp.status).summary,
        currentRevision:
          typeof payload.detail.current_revision === "number" ? payload.detail.current_revision : undefined,
        expectedRevision:
          typeof payload.detail.expected_revision === "number" ? payload.detail.expected_revision : undefined,
      };
    }
  } catch {
    // Non-JSON body; fall back cleanly.
  }
  return { message: `${fallback} (HTTP ${resp.status}).` };
}

export function CoEditedDocumentEditor({ bridge }: CoEditedDocumentEditorProps) {
  const [documents, setDocuments] = useState<CoEditedDocumentSummary[]>([]);
  const [selectedDoc, setSelectedDoc] = useState<CoEditedDocument | null>(null);
  const [draftBody, setDraftBody] = useState("");
  const [editNote, setEditNote] = useState("");

  const [showCreate, setShowCreate] = useState(false);
  const [newTitle, setNewTitle] = useState("");
  const [newBody, setNewBody] = useState("");
  const [newGoalId, setNewGoalId] = useState("");
  const [newTaskId, setNewTaskId] = useState("");

  const [loading, setLoading] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [conflict, setConflict] = useState<ConflictInfo | null>(null);

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const openSeqRef = useRef(0);
  const mutatingRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
      openSeqRef.current += 1;
    };
  }, []);

  const loadList = useCallback(async () => {
    const seq = ++loadSeqRef.current;
    setLoading(true);
    try {
      const resp = await bridge.apiFetch("/api/documents/coedit", { cache: "no-store" });
      if (!mountedRef.current || loadSeqRef.current !== seq) return;
      if (!resp.ok) {
        const parsed = await parseErrorResponse(resp, "Could not load co-edited documents");
        if (mountedRef.current) setError(parsed.message);
        return;
      }
      const data = (await resp.json()) as { documents?: CoEditedDocumentSummary[] };
      if (!mountedRef.current || loadSeqRef.current !== seq) return;
      setDocuments(Array.isArray(data.documents) ? data.documents : []);
    } catch (err) {
      if (mountedRef.current && loadSeqRef.current === seq) {
        setError(humanizeError(String(err)).summary);
      }
    } finally {
      if (mountedRef.current && loadSeqRef.current === seq) setLoading(false);
    }
  }, [bridge]);

  useEffect(() => {
    void loadList();
  }, [loadList]);

  const openDocument = useCallback(async (docId: string) => {
    const seq = ++openSeqRef.current;
    setBusyAction(`open:${docId}`);
    setError(null);
    setMessage(null);
    setConflict(null);
    try {
      const resp = await bridge.apiFetch(`/api/documents/coedit/${encodeURIComponent(docId)}`, {
        cache: "no-store",
      });
      if (!mountedRef.current || openSeqRef.current !== seq) return;
      if (!resp.ok) {
        const parsed = await parseErrorResponse(resp, "Could not load document");
        if (mountedRef.current && openSeqRef.current === seq) setError(parsed.message);
        return;
      }
      const doc = (await resp.json()) as CoEditedDocument;
      if (!mountedRef.current || openSeqRef.current !== seq) return;
      setSelectedDoc(doc);
      setDraftBody(doc.markdown_body);
      setEditNote("");
    } catch (err) {
      if (mountedRef.current && openSeqRef.current === seq) {
        setError(humanizeError(String(err)).summary);
      }
    } finally {
      if (mountedRef.current && openSeqRef.current === seq) setBusyAction(null);
    }
  }, [bridge]);

  const applyServerDoc = useCallback(
    (doc: CoEditedDocument, notice: string, options?: { preserveDraft?: boolean }) => {
      const keepDraft = options?.preserveDraft === true;
      setSelectedDoc(doc);
      if (!keepDraft) {
        setDraftBody(doc.markdown_body);
        setEditNote("");
      }
      setConflict(null);
      setError(null);
      setMessage(keepDraft ? `${notice} Unsaved editor draft preserved.` : notice);
      setDocuments((prev) => {
        const pendingCount = doc.proposals.filter((p) => p.status === CoEditProposalStatus.Pending).length;
        const nextSummary: CoEditedDocumentSummary = {
          doc_id: doc.doc_id,
          title: doc.title,
          goal_id: doc.goal_id ?? null,
          task_id: doc.task_id ?? null,
          current_revision: doc.current_revision,
          pending_proposal_count: pendingCount,
          created_at: doc.created_at,
          updated_at: doc.updated_at,
        };
        const others = prev.filter((item) => item.doc_id !== doc.doc_id);
        return [nextSummary, ...others];
      });
    },
    [],
  );

  const handleCreate = async () => {
    if (mutatingRef.current) return;
    if (!newTitle.trim()) {
      setError("Enter a document title first.");
      return;
    }
    mutatingRef.current = true;
    setBusyAction("create");
    setError(null);
    setMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/documents/coedit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: newTitle.trim(),
          initial_markdown: newBody,
          goal_id: newGoalId.trim() || null,
          task_id: newTaskId.trim() || null,
        }),
      });
      if (!resp.ok) {
        const parsed = await parseErrorResponse(resp, "Could not create document");
        if (mountedRef.current) setError(parsed.message);
        return;
      }
      const created = (await resp.json()) as CoEditedDocument;
      if (!mountedRef.current) return;
      setNewTitle("");
      setNewBody("");
      setNewGoalId("");
      setNewTaskId("");
      setShowCreate(false);
      applyServerDoc(created, `Created "${created.title}" (rev ${created.current_revision}).`);
    } catch (err) {
      if (mountedRef.current) setError(humanizeError(String(err)).summary);
    } finally {
      mutatingRef.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  };

  const handleSaveEdit = async () => {
    if (!selectedDoc || mutatingRef.current) return;
    mutatingRef.current = true;
    setBusyAction("save");
    setError(null);
    setMessage(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/documents/coedit/${encodeURIComponent(selectedDoc.doc_id)}`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            expected_revision: selectedDoc.current_revision,
            markdown_body: draftBody,
            note: editNote.trim(),
          }),
        },
      );
      if (!resp.ok) {
        const parsed = await parseErrorResponse(resp, "Could not save edit");
        if (!mountedRef.current) return;
        if (resp.status === 409 && parsed.code === "coedit_revision_conflict") {
          setConflict({
            message: parsed.message,
            currentRevision: parsed.currentRevision,
            expectedRevision: parsed.expectedRevision,
          });
        } else {
          setError(parsed.message);
        }
        return;
      }
      const updated = (await resp.json()) as CoEditedDocument;
      if (mountedRef.current) {
        applyServerDoc(updated, `Saved revision ${updated.current_revision}.`);
      }
    } catch (err) {
      if (mountedRef.current) setError(humanizeError(String(err)).summary);
    } finally {
      mutatingRef.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  };

  const handleDecideProposal = async (proposal: DocumentProposalItem, accept: boolean) => {
    if (!selectedDoc || mutatingRef.current) return;
    const isDirty = draftBody !== selectedDoc.markdown_body;
    mutatingRef.current = true;
    setBusyAction(`proposal:${proposal.proposal_id}`);
    setError(null);
    setMessage(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/documents/coedit/${encodeURIComponent(selectedDoc.doc_id)}/proposals/${encodeURIComponent(proposal.proposal_id)}/decide`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            expected_revision: selectedDoc.current_revision,
            accept,
          }),
        },
      );
      if (!resp.ok) {
        const parsed = await parseErrorResponse(resp, accept ? "Could not accept patch" : "Could not reject patch");
        if (!mountedRef.current) return;
        if (resp.status === 409 && parsed.code === "coedit_revision_conflict") {
          setConflict({
            message: parsed.message,
            currentRevision: parsed.currentRevision,
            expectedRevision: parsed.expectedRevision,
          });
        } else {
          setError(parsed.message);
        }
        return;
      }
      const updated = (await resp.json()) as CoEditedDocument;
      if (mountedRef.current) {
        applyServerDoc(
          updated,
          accept
            ? `Accepted patch for "${proposal.section_heading}" (rev ${updated.current_revision}).`
            : `Rejected patch for "${proposal.section_heading}".`,
          { preserveDraft: isDirty || !accept },
        );
      }
    } catch (err) {
      if (mountedRef.current) setError(humanizeError(String(err)).summary);
    } finally {
      mutatingRef.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  };

  const handleRevert = async (targetRevision: number) => {
    if (!selectedDoc || mutatingRef.current) return;
    const isDirty = draftBody !== selectedDoc.markdown_body;
    mutatingRef.current = true;
    setBusyAction(`revert:${targetRevision}`);
    setError(null);
    setMessage(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/documents/coedit/${encodeURIComponent(selectedDoc.doc_id)}/revert`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            expected_revision: selectedDoc.current_revision,
            target_revision: targetRevision,
          }),
        },
      );
      if (!resp.ok) {
        const parsed = await parseErrorResponse(resp, "Could not revert revision");
        if (!mountedRef.current) return;
        if (resp.status === 409 && parsed.code === "coedit_revision_conflict") {
          setConflict({
            message: parsed.message,
            currentRevision: parsed.currentRevision,
            expectedRevision: parsed.expectedRevision,
          });
        } else {
          setError(parsed.message);
        }
        return;
      }
      const updated = (await resp.json()) as CoEditedDocument;
      if (mountedRef.current) {
        applyServerDoc(
          updated,
          `Reverted to revision ${targetRevision} (new rev ${updated.current_revision}).`,
          { preserveDraft: isDirty },
        );
      }
    } catch (err) {
      if (mountedRef.current) setError(humanizeError(String(err)).summary);
    } finally {
      mutatingRef.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  };

  const handleExport = async () => {
    if (!selectedDoc || mutatingRef.current) return;
    mutatingRef.current = true;
    setBusyAction("export");
    setError(null);
    setMessage(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/documents/coedit/${encodeURIComponent(selectedDoc.doc_id)}/export`,
        { cache: "no-store" },
      );
      if (!resp.ok) {
        const parsed = await parseErrorResponse(resp, "Could not export Markdown");
        if (mountedRef.current) setError(parsed.message);
        return;
      }
      const rawContentType = (resp.headers.get("Content-Type") ?? "").split(";", 1)[0]?.trim().toLowerCase() ?? "";
      if (rawContentType !== "text/markdown" && rawContentType !== "text/plain") {
        if (mountedRef.current) {
          setError(`Blocked unexpected export content type: ${rawContentType || "missing"}.`);
        }
        return;
      }
      const fallbackName = sanitizeFilename(`${selectedDoc.doc_id}.md`, "document.md");
      const filename = filenameFromDisposition(resp.headers.get("Content-Disposition"), fallbackName);
      const markdownText = await resp.text();
      const blob = new Blob([markdownText], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = filename;
      anchor.rel = "noopener";
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => {
        URL.revokeObjectURL(url);
      }, 1000);
      if (mountedRef.current) setMessage(`Exported ${filename}.`);
    } catch (err) {
      if (mountedRef.current) setError(err instanceof Error ? err.message : "Could not export Markdown.");
    } finally {
      mutatingRef.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  };

  const pendingProposals = selectedDoc
    ? selectedDoc.proposals.filter((p) => p.status === CoEditProposalStatus.Pending)
    : [];
  const decidedProposals = selectedDoc
    ? selectedDoc.proposals.filter((p) => p.status !== CoEditProposalStatus.Pending)
    : [];
  const orderedRevisions = selectedDoc ? [...selectedDoc.revisions].reverse() : [];

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "12px" }} data-testid="coedit-documents-panel">
      <div className="px-row-between">
        <h2 className="px-title">Co-Edited Documents</h2>
        <div className="px-row-gap">
          <PixelButton
            variant={ButtonVariant.Primary}
            onClick={() => setShowCreate((prev) => !prev)}
          >
            <span>{showCreate ? "Cancel" : "New Document"}</span>
          </PixelButton>
          <PixelButton
            variant={ButtonVariant.Ghost}
            disabled={loading}
            onClick={() => void loadList()}
          >
            <PixelIcon name={PixelIconName.Refresh} />
            <span>Refresh</span>
          </PixelButton>
        </div>
      </div>

      {error ? (
        <div className="px-muted" role="alert" data-testid="coedit-error">
          {error}
        </div>
      ) : null}
      {message ? (
        <div className="px-muted" data-testid="coedit-message">
          {message}
        </div>
      ) : null}

      {showCreate ? (
        <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="coedit-create-form">
          <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
            <label className="px-label">
              Title
              <input
                type="text"
                className="px-input"
                aria-label="Document Title"
                value={newTitle}
                onChange={(e) => setNewTitle(e.target.value)}
                placeholder="Architecture Brief"
              />
            </label>
            <label className="px-label">
              Initial Markdown
              <textarea
                className="px-input"
                aria-label="Initial Markdown"
                rows={4}
                value={newBody}
                onChange={(e) => setNewBody(e.target.value)}
                placeholder="## Overview&#10;&#10;Draft notes..."
              />
            </label>
            <div className="px-row-gap">
              <input
                type="text"
                className="px-input"
                aria-label="Goal ID (optional)"
                value={newGoalId}
                onChange={(e) => setNewGoalId(e.target.value)}
                placeholder="Goal ID (optional)"
              />
              <input
                type="text"
                className="px-input"
                aria-label="Task ID (optional)"
                value={newTaskId}
                onChange={(e) => setNewTaskId(e.target.value)}
                placeholder="Task ID (optional)"
              />
            </div>
            <div>
              <PixelButton
                variant={ButtonVariant.Primary}
                disabled={busyAction === "create"}
                onClick={() => void handleCreate()}
              >
                <span>Create Document</span>
              </PixelButton>
            </div>
          </div>
        </PixelFrame>
      ) : null}

      {documents.length === 0 ? (
        <div className="px-muted">No co-edited documents yet.</div>
      ) : (
        <ul className="px-list" data-testid="coedit-document-list">
          {documents.map((doc) => (
            <li key={doc.doc_id} className="px-list-item">
              <div className="px-row-between">
                <strong>{doc.title}</strong>
                <div className="px-row-gap">
                  <PixelBadge tone={BadgeTone.Off}>rev {doc.current_revision}</PixelBadge>
                  {doc.pending_proposal_count > 0 ? (
                    <PixelBadge tone={BadgeTone.NeedsYou}>
                      {doc.pending_proposal_count} pending
                    </PixelBadge>
                  ) : null}
                  <PixelButton
                    variant={selectedDoc?.doc_id === doc.doc_id ? ButtonVariant.Primary : ButtonVariant.Secondary}
                    disabled={mutatingRef.current}
                    onClick={() => void openDocument(doc.doc_id)}
                  >
                    <span>Open</span>
                  </PixelButton>
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}

      {selectedDoc ? (
        <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="coedit-active-editor">
          <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
            <div className="px-row-between">
              <div>
                <h3 className="px-title">{selectedDoc.title}</h3>
                <div className="px-muted">
                  {selectedDoc.doc_id}
                  {selectedDoc.goal_id ? ` · Goal: ${selectedDoc.goal_id}` : ""}
                  {selectedDoc.task_id ? ` · Task: ${selectedDoc.task_id}` : ""}
                </div>
              </div>
              <div className="px-row-gap">
                <PixelBadge tone={BadgeTone.Off}>rev {selectedDoc.current_revision}</PixelBadge>
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  disabled={busyAction !== null}
                  onClick={() => void handleExport()}
                >
                  <span>Export Markdown</span>
                </PixelButton>
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  disabled={busyAction !== null}
                  onClick={() => void openDocument(selectedDoc.doc_id)}
                >
                  <span>Reload Latest</span>
                </PixelButton>
              </div>
            </div>

            {conflict ? (
              <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="coedit-conflict-banner">
                <div className="px-row-between" role="alert">
                  <span>
                    Revision conflict: {conflict.message} Your local draft is preserved.
                  </span>
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    onClick={() => void openDocument(selectedDoc.doc_id)}
                  >
                    <span>Reload Latest</span>
                  </PixelButton>
                </div>
              </PixelFrame>
            ) : null}

            <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
              <textarea
                className="px-input"
                aria-label="Document Markdown Editor"
                data-testid="coedit-markdown-textarea"
                rows={10}
                value={draftBody}
                onChange={(e) => setDraftBody(e.target.value)}
              />
              <div className="px-row-gap">
                <input
                  type="text"
                  className="px-input"
                  aria-label="Revision note"
                  value={editNote}
                  onChange={(e) => setEditNote(e.target.value)}
                  placeholder="Revision note (optional)"
                />
                <PixelButton
                  variant={ButtonVariant.Primary}
                  disabled={busyAction !== null}
                  onClick={() => void handleSaveEdit()}
                >
                  <span>Save Edit</span>
                </PixelButton>
              </div>
            </div>

            <div data-testid="coedit-proposals-panel">
              <div className="px-label">Pending Seraph Patches ({pendingProposals.length})</div>
              {pendingProposals.length === 0 ? (
                <div className="px-muted">No pending proposals.</div>
              ) : (
                <ul className="px-list">
                  {pendingProposals.map((proposal) => {
                    const diffLines = formatDiffLines(proposal.base_section_body, proposal.proposed_body);
                    return (
                      <li key={proposal.proposal_id} className="px-list-item">
                        <div className="px-row-between">
                          <strong>{proposal.section_heading}</strong>
                          <div className="px-row-gap">
                            <PixelBadge tone={proposalTone(String(proposal.status))}>
                              {String(proposal.status)}
                            </PixelBadge>
                            <PixelBadge tone={BadgeTone.Off}>base rev {proposal.base_revision}</PixelBadge>
                          </div>
                        </div>
                        <div className="px-muted">
                          {proposal.rationale}
                          {proposal.source_ref ? ` · Source: ${proposal.source_ref}` : ""}
                        </div>
                        <pre className="px-msg-body" data-testid={`coedit-diff-${proposal.proposal_id}`}>
                          {diffLines.join("\n")}
                        </pre>
                        <div className="px-row-gap">
                          <PixelButton
                            variant={ButtonVariant.Primary}
                            disabled={busyAction !== null}
                            onClick={() => void handleDecideProposal(proposal, true)}
                          >
                            <span>Accept Patch</span>
                          </PixelButton>
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            disabled={busyAction !== null}
                            onClick={() => void handleDecideProposal(proposal, false)}
                          >
                            <span>Reject Patch</span>
                          </PixelButton>
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
              {decidedProposals.length > 0 ? (
                <div className="px-muted" style={{ marginTop: "6px" }}>
                  Decided:{" "}
                  {decidedProposals
                    .map((p) => `${p.section_heading} (${p.status}${p.applied_revision ? ` -> rev ${p.applied_revision}` : ""})`)
                    .join(" · ")}
                </div>
              ) : null}
            </div>

            <div data-testid="coedit-history-panel">
              <div className="px-label">Revision History ({selectedDoc.revisions.length})</div>
              <ul className="px-list">
                {orderedRevisions.map((rev) => (
                  <li key={rev.revision} className="px-list-item">
                    <div className="px-row-between">
                      <div className="px-row-gap">
                        <strong>rev {rev.revision}</strong>
                        <PixelBadge tone={authorTone(String(rev.author))}>
                          {String(rev.author)}
                        </PixelBadge>
                        {rev.reverted_from_revision ? (
                          <PixelBadge tone={BadgeTone.Off}>
                            reverted from rev {rev.reverted_from_revision}
                          </PixelBadge>
                        ) : null}
                        {rev.proposal_id ? (
                          <PixelBadge tone={BadgeTone.Off}>{rev.proposal_id}</PixelBadge>
                        ) : null}
                      </div>
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={
                          rev.revision === selectedDoc.current_revision
                          || busyAction !== null
                        }
                        onClick={() => void handleRevert(rev.revision)}
                      >
                        <span>Revert</span>
                      </PixelButton>
                    </div>
                    {rev.note ? <div className="px-muted">{rev.note}</div> : null}
                  </li>
                ))}
              </ul>
            </div>
          </div>
        </PixelFrame>
      ) : null}
    </div>
  );
}
