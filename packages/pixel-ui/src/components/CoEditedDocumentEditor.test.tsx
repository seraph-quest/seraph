import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CoEditAuthorKind,
  CoEditedDocumentEditor,
  CoEditProposalStatus,
  type CoEditedDocument,
} from "./CoEditedDocumentEditor";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import { AudioOwnership, CompanionState, HostPlatform, ThemeMode } from "../types";

const BASE_SNAPSHOT: ChatSnapshot = {
  messages: [],
  sessions: [],
  sessionId: "sess-1",
  connected: true,
  busy: false,
  runtimeStatus: { ready: true, label: "Ready" },
  theme: ThemeMode.Night,
  speakEnabled: false,
  voiceState: CompanionState.Idle,
  voiceRms: 0,
  partialTranscript: "",
  voiceError: null,
};

function makeBridge(
  apiFetch: SeraphHostBridge["apiFetch"],
  apiFetchBinary?: SeraphHostBridge["apiFetchBinary"],
): SeraphHostBridge {
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch,
    ...(apiFetchBinary ? { apiFetchBinary } : {}),
    getSnapshot: () => BASE_SNAPSHOT,
    subscribe: () => () => {},
    sendMessage: async () => {},
    selectSession: async () => {},
    newSession: () => {},
    refreshRuntimeStatus: async () => {},
    setTheme: () => {},
    startVoiceInput: async () => {},
    stopVoiceInput: async () => {},
    bargeIn: async () => {},
    setSpeakEnabled: async () => {},
  };
}

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function sampleDoc(overrides?: Partial<CoEditedDocument>): CoEditedDocument {
  return {
    schema_version: 1,
    doc_id: "doc-1234abcd",
    owner_principal_id: "alice",
    title: "Architecture Spec",
    goal_id: "goal-1",
    task_id: null,
    current_revision: 2,
    markdown_body: "## Overview\n\nCurrent text.\n",
    sections: [{ heading: "Overview", body: "Current text." }],
    revisions: [
      {
        revision: 1,
        author: CoEditAuthorKind.Operator,
        created_at: "2026-12-27T08:00:00Z",
        markdown_body: "## Overview\n\nInitial text.\n",
        note: "Initial draft",
        content_sha256: "a".repeat(64),
      },
      {
        revision: 2,
        author: CoEditAuthorKind.Operator,
        created_at: "2026-12-27T08:05:00Z",
        markdown_body: "## Overview\n\nCurrent text.\n",
        note: "Refined",
        content_sha256: "b".repeat(64),
      },
    ],
    proposals: [
      {
        proposal_id: "prop-9999aaaa",
        section_heading: "Overview",
        base_revision: 2,
        base_section_body: "Current text.",
        proposed_body: "Proposed text.",
        rationale: "Tighten wording",
        source_ref: "note:1",
        author: CoEditAuthorKind.Seraph,
        status: CoEditProposalStatus.Pending,
        created_at: "2026-12-27T08:06:00Z",
      },
    ],
    created_at: "2026-12-27T08:00:00Z",
    updated_at: "2026-12-27T08:06:00Z",
    ...overrides,
  };
}

describe("CoEditedDocumentEditor", () => {
  const createObjectURL = vi.fn(() => "blob:coedit-export-1");
  const revokeObjectURL = vi.fn();

  beforeEach(() => {
    createObjectURL.mockClear();
    revokeObjectURL.mockClear();
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL,
      revokeObjectURL,
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("lists, opens, shows CAS conflict while preserving draft, and saves cleanly", async () => {
    let returnConflict = true;

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const parsedBody = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;

      if (path === "/api/documents/coedit" && method === "GET") {
        return jsonResp({
          documents: [
            {
              doc_id: "doc-1234abcd",
              title: "Architecture Spec",
              goal_id: "goal-1",
              task_id: null,
              current_revision: 2,
              pending_proposal_count: 1,
              created_at: "2026-12-27T08:00:00Z",
              updated_at: "2026-12-27T08:06:00Z",
            },
          ],
        });
      }
      if (path === "/api/documents/coedit/doc-1234abcd" && method === "GET") {
        return jsonResp(sampleDoc());
      }
      if (path === "/api/documents/coedit/doc-1234abcd" && method === "PUT") {
        if (returnConflict) {
          returnConflict = false;
          return jsonResp(
            {
              detail: {
                code: "coedit_revision_conflict",
                message: "Document is at revision 3, expected 2",
                current_revision: 3,
                expected_revision: 2,
              },
            },
            409,
          );
        }
        return jsonResp(sampleDoc({ current_revision: 3, markdown_body: parsedBody.markdown_body }));
      }
      return jsonResp({}, 404);
    });

    render(<CoEditedDocumentEditor bridge={makeBridge(apiFetch)} />);

    expect(await screen.findByText("Architecture Spec")).toBeTruthy();
    expect(screen.getByText("1 pending")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    const textarea = (await screen.findByTestId("coedit-markdown-textarea")) as HTMLTextAreaElement;
    expect(textarea.value).toContain("Current text.");

    // Trigger CAS conflict and verify local draft is preserved.
    fireEvent.change(textarea, { target: { value: "## Overview\n\nMy unsaved draft.\n" } });
    fireEvent.click(screen.getByRole("button", { name: "Save Edit" }));
    expect(await screen.findByTestId("coedit-conflict-banner")).toBeTruthy();
    expect(textarea.value).toContain("My unsaved draft.");

    // Save again succeeds cleanly and clears conflict.
    fireEvent.click(screen.getByRole("button", { name: "Save Edit" }));
    await waitFor(() => {
      expect(screen.queryByTestId("coedit-conflict-banner")).toBeNull();
    });
  });

  it("renders proposal diff, accepts patch, reverts revision, and exports Markdown", async () => {
    const calls: Array<{ path: string; method: string; body?: unknown }> = [];

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const parsedBody = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
      calls.push({ path, method, body: parsedBody });

      if (path === "/api/documents/coedit" && method === "GET") {
        return jsonResp({
          documents: [
            {
              doc_id: "doc-1234abcd",
              title: "Architecture Spec",
              goal_id: "goal-1",
              task_id: null,
              current_revision: 2,
              pending_proposal_count: 1,
              created_at: "2026-12-27T08:00:00Z",
              updated_at: "2026-12-27T08:06:00Z",
            },
          ],
        });
      }
      if (path === "/api/documents/coedit/doc-1234abcd" && method === "GET") {
        return jsonResp(sampleDoc());
      }
      if (
        path === "/api/documents/coedit/doc-1234abcd/proposals/prop-9999aaaa/decide"
        && method === "POST"
      ) {
        return jsonResp(
          sampleDoc({
            current_revision: 3,
            markdown_body: "## Overview\n\nProposed text.\n",
            proposals: [
              {
                ...sampleDoc().proposals[0],
                status: CoEditProposalStatus.Accepted,
                decided_at: "2026-12-27T08:10:00Z",
                applied_revision: 3,
              },
            ],
          }),
        );
      }
      if (path === "/api/documents/coedit/doc-1234abcd/revert" && method === "POST") {
        return jsonResp(
          sampleDoc({
            current_revision: 4,
            markdown_body: "## Overview\n\nInitial text.\n",
            proposals: [],
          }),
        );
      }
      if (path === "/api/documents/coedit/doc-1234abcd/export" && method === "GET") {
        return new Response("# Architecture Spec\n\n## Overview\n\nInitial text.\n", {
          status: 200,
          headers: {
            "Content-Type": "text/markdown; charset=utf-8",
            "Content-Disposition": 'attachment; filename="Architecture-Spec.md"',
          },
        });
      }
      return jsonResp({}, 404);
    });

    render(<CoEditedDocumentEditor bridge={makeBridge(apiFetch)} />);

    expect(await screen.findByText("Architecture Spec")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    expect(await screen.findByTestId("coedit-markdown-textarea")).toBeTruthy();

    const diffEl = screen.getByTestId("coedit-diff-prop-9999aaaa");
    expect(diffEl.textContent).toContain("- Current text.");
    expect(diffEl.textContent).toContain("+ Proposed text.");

    fireEvent.click(screen.getByRole("button", { name: "Accept Patch" }));
    await waitFor(() => {
      expect(calls).toContainEqual({
        path: "/api/documents/coedit/doc-1234abcd/proposals/prop-9999aaaa/decide",
        method: "POST",
        body: { expected_revision: 2, accept: true },
      });
    });

    const revertButtons = screen.getAllByRole("button", { name: "Revert" });
    fireEvent.click(revertButtons[revertButtons.length - 1]);
    await waitFor(() => {
      expect(calls).toContainEqual({
        path: "/api/documents/coedit/doc-1234abcd/revert",
        method: "POST",
        body: { expected_revision: 3, target_revision: 1 },
      });
    });

    fireEvent.click(screen.getByRole("button", { name: "Export Markdown" }));
    expect(await screen.findByText("Exported Architecture-Spec.md.")).toBeTruthy();
    // Deferred revocation: not revoked synchronously on click.
    expect(revokeObjectURL).not.toHaveBeenCalled();
  });

  it("refuses export with missing Content-Type header", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/documents/coedit") {
        return jsonResp({
          documents: [
            {
              doc_id: "doc-1234abcd",
              title: "Architecture Spec",
              goal_id: null,
              task_id: null,
              current_revision: 2,
              pending_proposal_count: 0,
              created_at: "2026-12-27T08:00:00Z",
              updated_at: "2026-12-27T08:06:00Z",
            },
          ],
        });
      }
      if (path === "/api/documents/coedit/doc-1234abcd") {
        return jsonResp(sampleDoc({ proposals: [] }));
      }
      if (path === "/api/documents/coedit/doc-1234abcd/export") {
        // Use a minimal Response-like object because Fetch auto-adds text/plain to string bodies.
        return {
          ok: true,
          status: 200,
          headers: new Headers(),
          text: async () => "# Architecture Spec\n",
        } as unknown as Response;
      }
      return jsonResp({}, 404);
    });

    render(<CoEditedDocumentEditor bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Architecture Spec")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    await screen.findByTestId("coedit-markdown-textarea");

    fireEvent.click(screen.getByRole("button", { name: "Export Markdown" }));
    expect(await screen.findByTestId("coedit-error")).toBeTruthy();
    expect(createObjectURL).not.toHaveBeenCalled();
  });

  it("preserves dirty draft when rejecting a proposal and guards stale openDocument responses", async () => {
    let resolveSlowA!: (resp: Response) => void;
    const slowA = new Promise<Response>((resolve) => {
      resolveSlowA = resolve;
    });

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      if (path === "/api/documents/coedit" && method === "GET") {
        return jsonResp({
          documents: [
            {
              doc_id: "doc-aaaa1111",
              title: "Doc A",
              current_revision: 2,
              pending_proposal_count: 1,
              created_at: "2026-12-27T08:00:00Z",
              updated_at: "2026-12-27T08:06:00Z",
            },
            {
              doc_id: "doc-bbbb2222",
              title: "Doc B",
              current_revision: 2,
              pending_proposal_count: 1,
              created_at: "2026-12-27T08:00:00Z",
              updated_at: "2026-12-27T08:07:00Z",
            },
          ],
        });
      }
      if (path === "/api/documents/coedit/doc-aaaa1111") {
        return slowA;
      }
      if (path === "/api/documents/coedit/doc-bbbb2222" && method === "GET") {
        return jsonResp(sampleDoc({ doc_id: "doc-bbbb2222", title: "Doc B", markdown_body: "## B\n\nBody B.\n" }));
      }
      if (path === "/api/documents/coedit/doc-bbbb2222/proposals/prop-9999aaaa/decide") {
        return jsonResp(
          sampleDoc({
            doc_id: "doc-bbbb2222",
            title: "Doc B",
            markdown_body: "## B\n\nBody B.\n",
            proposals: [
              { ...sampleDoc().proposals[0], status: CoEditProposalStatus.Rejected },
            ],
          }),
        );
      }
      return jsonResp({}, 404);
    });

    render(<CoEditedDocumentEditor bridge={makeBridge(apiFetch)} />);
    const openButtons = await screen.findAllByRole("button", { name: "Open" });
    fireEvent.click(openButtons[0]); // slow Doc A starts
    fireEvent.click(openButtons[1]); // fast Doc B starts and wins
    const textarea = (await screen.findByTestId("coedit-markdown-textarea")) as HTMLTextAreaElement;
    expect(textarea.value).toContain("Body B.");

    // Late response from Doc A arrives and must be ignored.
    resolveSlowA(jsonResp(sampleDoc({ doc_id: "doc-aaaa1111", title: "Doc A", markdown_body: "## A\n\nBody A.\n" })));
    await waitFor(() => {
      expect(textarea.value).toContain("Body B.");
      expect(textarea.value).not.toContain("Body A.");
    });

    fireEvent.change(textarea, { target: { value: "## B\n\nUnsaved operator edit.\n" } });
    fireEvent.click(screen.getByRole("button", { name: "Reject Patch" }));
    expect(await screen.findByText(/Unsaved editor draft preserved/i)).toBeTruthy();
    expect(textarea.value).toContain("Unsaved operator edit.");
  });

  it("creates a new document", async () => {
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/documents/coedit" && (!init?.method || init.method === "GET")) {
        return jsonResp({ documents: [] });
      }
      if (path === "/api/documents/coedit" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        return jsonResp(
          sampleDoc({
            doc_id: "doc-new11111",
            title: body.title,
            markdown_body: body.initial_markdown,
            current_revision: 1,
            proposals: [],
          }),
          201,
        );
      }
      return jsonResp({}, 404);
    });

    render(<CoEditedDocumentEditor bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("No co-edited documents yet.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "New Document" }));
    fireEvent.change(screen.getByLabelText("Document Title"), { target: { value: "Roadmap Draft" } });
    fireEvent.change(screen.getByLabelText("Initial Markdown"), { target: { value: "## Goals\n\nShip v1\n" } });
    fireEvent.click(screen.getByRole("button", { name: "Create Document" }));

    expect(await screen.findByTestId("coedit-active-editor")).toBeTruthy();
    expect(screen.getAllByText("Roadmap Draft").length).toBeGreaterThan(0);
  });
});
