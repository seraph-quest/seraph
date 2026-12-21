import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { WorkBoardNewTaskMenu } from "./WorkBoardNewTaskMenu";
import { WorkBoardTaskInspector } from "./WorkBoardTaskInspector";

function jsonResp(data: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: async () => data,
    text: async () => (typeof data === "string" ? data : JSON.stringify(data)),
  } as unknown as Response;
}

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
  return { apiFetch } as unknown as SeraphHostBridge;
}

describe("WorkBoardNewTaskMenu (real backend contracts)", () => {
  it("submits GeneralTaskCreate for describe mode and maps task-type availability", async () => {
    const calls: Array<{ url: string; body?: Record<string, unknown> }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
      calls.push({ url, body });
      if (url === "/api/work-board/task-types") {
        return jsonResp({
          task_types: [
            { id: "describe", label: "Describe", description: "General task", available: true },
            { id: "research", label: "Research Dossier", description: "Cited synthesis", available: false, unavailable_reason: "service_off" },
          ],
        });
      }
      if (url === "/api/work-board/general-tasks") {
        return jsonResp({ task: { task_id: "g-task-1" }, idempotent_replay: false });
      }
      return jsonResp({}, false, 404);
    });

    const onCreated = vi.fn();
    render(
      <WorkBoardNewTaskMenu
        bridge={makeBridge(apiFetch)}
        goals={[{ id: "goal-1", title: "Ship P8", revision: 3 }]}
        onCreated={onCreated}
        onClose={vi.fn()}
      />,
    );

    expect(await screen.findByText(/Unavailable: service_off/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Create Typed Task/i })).toBeDisabled();

    fireEvent.change(screen.getByLabelText("Typed Task Mode"), { target: { value: "describe" } });
    fireEvent.change(screen.getByLabelText("Typed Task Title"), { target: { value: "Draft summary" } });
    fireEvent.change(screen.getByLabelText("Typed Task Instructions"), { target: { value: "Summarize notes" } });
    fireEvent.click(screen.getByLabelText("Acknowledge inference egress"));
    fireEvent.click(screen.getByRole("button", { name: /Create Typed Task/i }));

    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    const genCall = calls.find((c) => c.url === "/api/work-board/general-tasks");
    expect(genCall?.body).toMatchObject({
      goal_revision: 3,
      input: {
        schema_version: 1,
        goal_ref: "goal-1",
        intent: "Summarize notes",
        requested_output: { type: "object", title: "Draft summary" },
        inference_egress_acknowledged: true,
      },
    });
  });

  it("stages research dossier with artifact_id, status todo, and validates URL/line bounds", async () => {
    const calls: Array<{ url: string; body?: Record<string, unknown> }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
      calls.push({ url, body });
      if (url === "/api/work-board/task-types") {
        return jsonResp({ task_types: [{ id: "research", label: "Research", description: "Cited", available: true }] });
      }
      if (url === "/api/work-board/input-artifacts") {
        return jsonResp({ artifact_id: "art-99", revision: 1 });
      }
      if (url === "/api/work-board/tasks") {
        return jsonResp({ task: { task_id: "t-res-99" } });
      }
      return jsonResp({}, false, 404);
    });

    const onCreated = vi.fn();
    render(
      <WorkBoardNewTaskMenu
        bridge={makeBridge(apiFetch)}
        goals={[{ id: "goal-1", title: "Ship P8", revision: 2 }]}
        onCreated={onCreated}
        onClose={vi.fn()}
      />,
    );

    await screen.findByText(/Research: ready/);
    fireEvent.change(screen.getByLabelText("Typed Task Title"), { target: { value: "Check ADR-040" } });
    fireEvent.change(screen.getByLabelText("Research Question"), { target: { value: "What are the bounds?" } });
    fireEvent.change(screen.getByLabelText("Research Source URL"), { target: { value: "http://insecure.example" } });
    fireEvent.click(screen.getByLabelText("Acknowledge source egress"));
    fireEvent.click(screen.getByRole("button", { name: /Create Typed Task/i }));
    expect(await screen.findByText(/must use https:\/\//)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Research Source URL"), { target: { value: "https://example.org/adr.txt" } });
    fireEvent.change(screen.getByLabelText("Source Last Line"), { target: { value: "12abc" } });
    fireEvent.click(screen.getByRole("button", { name: /Create Typed Task/i }));
    expect(await screen.findByText(/valid line numbers/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Source Last Line"), { target: { value: "120" } });
    fireEvent.click(screen.getByRole("button", { name: /Create Typed Task/i }));

    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    const taskCall = calls.find((c) => c.url === "/api/work-board/tasks");
    expect(taskCall?.body).toMatchObject({
      status: "todo",
      capability_id: "work.research-dossier.v1",
      input_artifact_id: "art-99",
    });
  });

  it("reserves document pair using artifact_id and allows discarding on upload failure", async () => {
    const calls: string[] = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      calls.push(`${init?.method ?? "GET"} ${url}`);
      if (url === "/api/work-board/task-types") {
        return jsonResp({ task_types: [{ id: "document-compare", label: "Doc Compare", description: "Compare", available: true }] });
      }
      if (url === "/api/work-board/document-pairs") {
        return jsonResp({ artifact_id: "pair-1", revision: 1 });
      }
      if (url.includes("/sources/pdf")) {
        return jsonResp({}, false, 500);
      }
      if (url === "/api/work-board/document-pairs/pair-1") {
        return jsonResp({ artifact_id: "pair-1", revision: 3 });
      }
      if (url === "/api/work-board/document-pairs/pair-1/discard") {
        const parsed = typeof init?.body === "string" ? (JSON.parse(init.body) as { expected_revision?: number }) : {};
        expect(parsed.expected_revision).toBe(3);
        return jsonResp({ discarded: true });
      }
      return jsonResp({}, false, 404);
    });

    render(
      <WorkBoardNewTaskMenu
        bridge={makeBridge(apiFetch)}
        goals={[{ id: "goal-1", title: "Ship P8", revision: 1 }]}
        onCreated={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    await screen.findByText(/Doc Compare: ready/);
    fireEvent.change(screen.getByLabelText("Typed Task Mode"), { target: { value: "document-compare" } });
    fireEvent.change(screen.getByLabelText("Typed Task Title"), { target: { value: "Compare invoices" } });
    const pdf = new File([new Uint8Array([37, 80, 68, 70])], "a.pdf", { type: "application/pdf" });
    const csv = new File(["sku,total\nA,1\n"], "a.csv", { type: "text/csv" });
    Object.defineProperty(pdf, "arrayBuffer", { value: async () => new Uint8Array([37, 80, 68, 70]).buffer });
    Object.defineProperty(csv, "arrayBuffer", { value: async () => new TextEncoder().encode("sku,total\nA,1\n").buffer });
    fireEvent.change(screen.getByLabelText("Comparison PDF File"), { target: { files: [pdf] } });
    fireEvent.change(screen.getByLabelText("Comparison CSV File"), { target: { files: [csv] } });

    fireEvent.click(screen.getByRole("button", { name: /Create Typed Task/i }));
    expect(await screen.findByText(/Discard the reserved pair/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Discard Reserved Pair" }));

    await waitFor(() => expect(calls).toContain("POST /api/work-board/document-pairs/pair-1/discard"));
  });
});

describe("WorkBoardTaskInspector (real backend contracts)", () => {
  it("surfaces research cancel pending state and gates document compare on report_available", async () => {
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      if (url === "/api/work-board/tasks/t-res") {
        return jsonResp({ task: { task_id: "t-res", title: "Research", goal_id: "g-1", status: "running", task_revision: 3, capability_id: "work.research-dossier.v1" } });
      }
      if (url === "/api/work-board/tasks/t-res/research") {
        return jsonResp({ task_id: "t-res", task_revision: 3, status: "running", phase: "waiting_children", cancel_available: true, report_available: false });
      }
      if (url === "/api/work-board/tasks/t-res/research/cancel" && init?.method === "POST") {
        return jsonResp({
          cancellation: { completed: false, cancellation_pending: true, reason: "child_in_flight", unknown_liability_preserved: true },
          research: { task_id: "t-res", task_revision: 4, status: "cancelling", phase: "waiting_children", cancel_available: false, report_available: false },
        });
      }
      if (url === "/api/work-board/tasks/t-doc") {
        return jsonResp({ task: { task_id: "t-doc", title: "Doc Compare", goal_id: "g-1", status: "blocked", task_revision: 2, capability_id: "work.document-compare.v1" } });
      }
      if (url === "/api/work-board/tasks/t-doc/document-comparison") {
        return jsonResp({
          task_id: "t-doc", task_revision: 2, status: "failed", reason_code: "document_supervisor_interrupted",
          cleanup_proven: false, quiescence_recorded: false, recoverable: false, retryable: true, report_available: false,
        });
      }
      return jsonResp({}, false, 404);
    });

    const { rerender } = render(
      <WorkBoardTaskInspector bridge={makeBridge(apiFetch)} taskId="t-res" onUpdated={vi.fn()} onClose={vi.fn()} />,
    );
    await screen.findByTestId("inspector-research-panel");
    fireEvent.click(screen.getByRole("button", { name: "Cancel Research" }));
    expect(await screen.findByText(/cancellation pending: child_in_flight \(unknown liability preserved\)/)).toBeInTheDocument();

    rerender(<WorkBoardTaskInspector bridge={makeBridge(apiFetch)} taskId="t-doc" onUpdated={vi.fn()} onClose={vi.fn()} />);
    expect(await screen.findByText("document_supervisor_interrupted")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Read Report" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reconcile" })).toBeInTheDocument();
  });

  it("handles source-owned repo repair 9-field iteration consent and resets state on taskId switch", async () => {
    const calls: Array<{ url: string; body?: Record<string, unknown> }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
      calls.push({ url, body });
      if (url === "/api/work-board/tasks/t-src") {
        return jsonResp({
          task: {
            task_id: "t-src",
            title: "Repair parser",
            goal_id: "g-1",
            status: "waiting_approval",
            task_revision: 5,
            capability_id: "agent.task.v1",
            repository_review: { repository_job_id: "repo-job-1" },
          },
        });
      }
      if (url === "/api/workflows/repo-repair/repo-job-1") {
        return jsonResp({
          job_id: "repo-job-1",
          revision: 7,
          status: "paused",
          source_recovery: { available: true },
          patch_proposal: { proposal_id: "prop-1", revision: 2, approval_id: "appr-1", status: "awaiting_approval" },
          approval: { id: "appr-1", status: "approved" },
        });
      }
      if (url === "/api/workflows/repo-repair/repo-job-1/source-preview") {
        return jsonResp({
          job_id: "repo-job-1",
          revision: 7,
          repository_review: { iteration_index: 1, iteration_id: "1".repeat(64), preparation_digest: "2".repeat(64) },
          source_packet: {
            artifact_sha256: "3".repeat(64),
            source_manifest_sha256: "4".repeat(64),
            selected_files: [{ path: "src/parser.py", size_bytes: 128, sha256: "5".repeat(64) }],
          },
          egress: {
            effective_profile_id: "near-tee-qwen",
            effective_upstream: "near-tee",
            provider_plaintext_disclosure: "Source leaves host to NEAR TEE.",
            request_body: { model: "qwen4-35b-a3b" },
            request_body_digest: "6".repeat(64),
            request_route_digest: "7".repeat(64),
            egress_envelope_digest: "8".repeat(64),
            diagnostics_digest: "9".repeat(64),
            diagnostics: { summary: "pytest failed on test_parse" },
            redaction_version: "v2",
          },
        });
      }
      if (url === "/api/workflows/repo-repair/repo-job-1/code-egress-consent") {
        return jsonResp({ ok: true });
      }
      if (url === "/api/work-board/tasks/t-other") {
        return jsonResp({ task: { task_id: "t-other", title: "Other task", goal_id: "g-1", status: "done", task_revision: 1, capability_id: "agent.task.v1" } });
      }
      if (url === "/api/work-board/tasks/t-other/save-method") {
        return jsonResp({
          task_id: "t-other",
          expected_revision: 1,
          eligible: true,
          reason_code: "verified_completed_procedure_source",
          source_attempt: "att-1",
          parameter_offers: [],
        });
      }
      if (url === "/api/work-board/tasks/t-other/save-method" && init?.method === "POST") {
        return jsonResp({ proposal_id: "pm-1" });
      }
      return jsonResp({}, false, 404);
    });

    const { rerender } = render(
      <WorkBoardTaskInspector bridge={makeBridge(apiFetch)} taskId="t-src" onUpdated={vi.fn()} onClose={vi.fn()} />,
    );
    expect(await screen.findByTestId("inspector-repo-repair-panel")).toBeInTheDocument();
    // Egress checkbox is NOT rendered until source-preview is loaded.
    expect(screen.queryByLabelText("Confirm code egress consent")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Preview Source" }));
    expect(await screen.findByText(/Source leaves host to NEAR TEE/)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Confirm code egress consent"));
    expect(screen.getByLabelText("Confirm code egress consent")).toBeChecked();

    // Switching taskId immediately clears prior repo repair preview & consent checkbox.
    rerender(<WorkBoardTaskInspector bridge={makeBridge(apiFetch)} taskId="t-other" onUpdated={vi.fn()} onClose={vi.fn()} />);
    expect(screen.queryByLabelText("Confirm code egress consent")).not.toBeInTheDocument();
    expect(await screen.findByTestId("inspector-save-method-panel")).toBeInTheDocument();
  });

  it("posts exact 9-field iteration consent without expected_model_id", async () => {
    const calls: Array<{ url: string; body?: Record<string, unknown> }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
      calls.push({ url, body });
      if (url === "/api/work-board/tasks/t-iter") {
        return jsonResp({ task: { task_id: "t-iter", title: "Iter repair", goal_id: "g-1", status: "waiting_approval", task_revision: 2, capability_id: "agent.task.v1", repository_review: { repository_job_id: "rj-9" } } });
      }
      if (url === "/api/workflows/repo-repair/rj-9") {
        return jsonResp({ job_id: "rj-9", revision: 4, status: "paused", source_recovery: { available: true } });
      }
      if (url === "/api/workflows/repo-repair/rj-9/source-preview") {
        return jsonResp({
          job_id: "rj-9",
          revision: 4,
          repository_review: { iteration_index: 2, iteration_id: "1".repeat(64), preparation_digest: "2".repeat(64) },
          source_packet: { artifact_sha256: "3".repeat(64), source_manifest_sha256: "4".repeat(64), selected_files: [] },
          egress: {
            effective_profile_id: "near-tee-qwen",
            effective_upstream: "near-tee",
            request_body: { model: "qwen4-35b-a3b" },
            request_body_digest: "6".repeat(64),
            request_route_digest: "7".repeat(64),
            egress_envelope_digest: "8".repeat(64),
            diagnostics_digest: "9".repeat(64),
            diagnostics: { summary: "pytest failed on test_parse" },
            redaction_version: "v2",
          },
        });
      }
      if (url === "/api/workflows/repo-repair/rj-9/code-egress-consent") {
        return jsonResp({ ok: true });
      }
      return jsonResp({}, false, 404);
    });

    render(<WorkBoardTaskInspector bridge={makeBridge(apiFetch)} taskId="t-iter" onUpdated={vi.fn()} onClose={vi.fn()} />);
    await screen.findByTestId("inspector-repo-repair-panel");
    fireEvent.click(screen.getByRole("button", { name: "Preview Source" }));
    expect(await screen.findByText(/Redaction version: v2/)).toBeInTheDocument();
    expect(screen.getByTestId("repo-repair-diagnostics")).toHaveTextContent("pytest failed on test_parse");
    fireEvent.click(await screen.findByLabelText("Confirm code egress consent"));
    fireEvent.click(screen.getByRole("button", { name: "Approve Code Egress" }));

    await waitFor(() => {
      const consent = calls.find((c) => c.url === "/api/workflows/repo-repair/rj-9/code-egress-consent");
      expect(consent?.body).toMatchObject({
        expected_job_revision: 4,
        source_packet_digest: "3".repeat(64),
        expected_source_manifest_digest: "4".repeat(64),
        expected_profile_id: "near-tee-qwen",
        acknowledged_selected_source: true,
        expected_iteration_index: 2,
        expected_iteration_id: "1".repeat(64),
        expected_preparation_digest: "2".repeat(64),
        expected_request_body_digest: "6".repeat(64),
        expected_request_route_digest: "7".repeat(64),
        expected_egress_envelope_digest: "8".repeat(64),
        expected_diagnostics_digest: "9".repeat(64),
        expected_redaction_version: "v2",
        acknowledged_diagnostics: true,
      });
      expect(consent?.body).not.toHaveProperty("expected_model_id");
    });
  });

  it("saves a reusable method, enforces digests and reason, and re-fetches scope_digest after action", async () => {
    const calls: Array<{ url: string; method?: string; body?: Record<string, unknown> }> = [];
    let methodFetches = 0;
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
      calls.push({ url, method: init?.method, body });
      if (url === "/api/work-board/tasks/t-done") {
        return jsonResp({ task: { task_id: "t-done", title: "Done task", goal_id: "g-1", status: "done", task_revision: 3, capability_id: "agent.task.v1" } });
      }
      if (url === "/api/work-board/tasks/t-done/save-method" && init?.method !== "POST") {
        return jsonResp({ task_id: "t-done", expected_revision: 3, eligible: true, reason_code: "verified_completed_procedure_source", source_attempt: "att-7", parameter_offers: [] });
      }
      if (url === "/api/work-board/tasks/t-done/save-method" && init?.method === "POST") {
        return jsonResp({ proposal_id: "prop-m1" });
      }
      if (url === "/api/memory/task-methods/prop-m1") {
        methodFetches += 1;
        return jsonResp(
          methodFetches === 1
            ? { proposal_id: "prop-m1", status: "accepted", expected_revision: 2, artifact_digest: "a".repeat(64), scope_digest: "b".repeat(64), configured_baseline: true }
            : { proposal_id: "prop-m1", status: "accepted", expected_revision: 3, artifact_digest: "a".repeat(64), scope_digest: "c".repeat(64), configured_baseline: false },
        );
      }
      if (url === "/api/memory/task-methods/actions") {
        return jsonResp({ proposal_id: "prop-m1", status: "accepted", expected_revision: 3, configured_baseline: false });
      }
      return jsonResp({}, false, 404);
    });

    render(<WorkBoardTaskInspector bridge={makeBridge(apiFetch)} taskId="t-done" onUpdated={vi.fn()} onClose={vi.fn()} />);
    await screen.findByTestId("inspector-save-method-panel");
    fireEvent.click(screen.getByRole("button", { name: "Save as Method" }));

    await waitFor(() => {
      const saveCall = calls.find((c) => c.url === "/api/work-board/tasks/t-done/save-method" && c.method === "POST");
      expect(saveCall?.body).toMatchObject({ expected_revision: 3, source_attempt: "att-7", parameter_selections: [] });
    });

    const activateBtn = await screen.findByRole("button", { name: "Activate" });
    fireEvent.click(activateBtn);
    expect(await screen.findByText(/Provide a brief reason/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Procedure Review Reason"), { target: { value: "Verified workflow" } });
    fireEvent.click(activateBtn);

    await waitFor(() => {
      const actCall = calls.find((c) => c.url === "/api/memory/task-methods/actions");
      expect(actCall?.body).toMatchObject({
        proposal_id: "prop-m1",
        expected_revision: 2,
        artifact_digest: "a".repeat(64),
        scope_digest: "b".repeat(64),
        action: "activate",
        reason: "Verified workflow",
      });
      expect(methodFetches).toBe(2);
    });
  });

  it("calls canonical work-board source-recovery endpoint when task_revision is present", async () => {
    const calls: Array<{ url: string; method?: string; body?: Record<string, unknown> }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
      calls.push({ url, method: init?.method, body });
      if (url === "/api/work-board/tasks/t-rec") {
        return jsonResp({
          task: {
            task_id: "t-rec",
            title: "Wedged repair",
            goal_id: "g-1",
            status: "blocked",
            task_revision: 7,
            capability_id: "engineering.repo-repair.v1",
            repository_review: { repository_job_id: "rj-rec" },
          },
        });
      }
      if (url === "/api/workflows/repo-repair/rj-rec") {
        return jsonResp({
          job_id: "rj-rec",
          status: "unknown_external_effect",
          revision: 5,
          source_recovery: { state: "held_unknown" },
        });
      }
      if (url === "/api/work-board/tasks/t-rec/source-recovery" && init?.method === "POST") {
        return jsonResp({ outcome: "closed_no_result" });
      }
      return jsonResp({}, false, 404);
    });

    render(<WorkBoardTaskInspector bridge={makeBridge(apiFetch)} taskId="t-rec" onUpdated={vi.fn()} onClose={vi.fn()} />);
    await screen.findByTestId("inspector-repo-repair-panel");
    fireEvent.click(screen.getByRole("button", { name: "Reconcile Cleanup" }));

    await waitFor(() => {
      const recCall = calls.find((c) => c.url === "/api/work-board/tasks/t-rec/source-recovery" && c.method === "POST");
      expect(recCall?.body).toEqual({
        expected_task_revision: 7,
        expected_job_revision: 5,
        action: "reconcile_original_cleanup",
      });
      expect(calls.some((c) => c.url === "/api/workflows/repo-repair/rj-rec/source-recovery")).toBe(false);
    });
  });

  it("surfaces detail.code when canonical source-recovery fails", async () => {
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      if (url === "/api/work-board/tasks/t-rec-err") {
        return jsonResp({
          task: {
            task_id: "t-rec-err",
            title: "Wedged repair",
            goal_id: "g-1",
            status: "blocked",
            task_revision: 3,
            capability_id: "engineering.repo-repair.v1",
            repository_review: { repository_job_id: "rj-err" },
          },
        });
      }
      if (url === "/api/workflows/repo-repair/rj-err") {
        return jsonResp({
          job_id: "rj-err",
          status: "unknown_external_effect",
          revision: 2,
          source_recovery: { state: "held_unknown" },
        });
      }
      if (url === "/api/work-board/tasks/t-rec-err/source-recovery" && init?.method === "POST") {
        return jsonResp({ detail: { code: "PRODUCER_STILL_ALIVE" } }, false, 409);
      }
      return jsonResp({}, false, 404);
    });

    render(<WorkBoardTaskInspector bridge={makeBridge(apiFetch)} taskId="t-rec-err" onUpdated={vi.fn()} onClose={vi.fn()} />);
    await screen.findByTestId("inspector-repo-repair-panel");
    fireEvent.click(screen.getByRole("button", { name: "Reconcile Cleanup" }));

    expect(await screen.findByText(/HTTP 409: PRODUCER_STILL_ALIVE/)).toBeInTheDocument();
  });
});
