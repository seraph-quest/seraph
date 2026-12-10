import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GoalForm } from "./GoalForm";
import { GoalProgrammePanel } from "./GoalProgrammePanel";
import { useQuestStore } from "../../stores/questStore";
import type { GoalInfo } from "../../types";
import type { GoalProgramme } from "./goalProgrammeApi";

const goal: GoalInfo = { id: "goal-1", parent_id: null, path: "goal-1", level: "weekly", title: "Private title",
  description: "Private medical notes", status: "active", domain: "growth", start_date: null, due_date: null, sort_order: 0, revision: 4 };
const programme: GoalProgramme = { schema_version: "GoalProgramme.v1", id: "programme-1", goal_id: goal.id,
  goal_revision: 4, grant_revision: 3, public_brief: "Public release updates", brief_digest: "a".repeat(64),
  expires_at: "2026-10-15T12:00:00Z", confirmed_at: "2026-10-08T12:00:00Z", capability_ids: ["goal.public-discovery.v1"],
  budget: { max_outstanding_runs: 1 }, cadence: "daily", notification_limits: { per_day: 0 },
  state: "active", reason_code: null, recovery: null, artifact_prefix: "goal-programmes/goal-1/3/",
  issuer_root_id: "root-old", route_epoch: 2, route_digest: "b".repeat(64), review_digest: "c".repeat(64) };
const response = (payload: unknown, status = 200) => ({ ok: status < 400, status, json: async () => payload });
const fetchMock = vi.fn();
let stored: GoalProgramme[];
let previewed: GoalProgramme;
function renderEditor() { return render(<GoalForm goal={goal} onClose={vi.fn()} />); }
async function preview() {
  await waitFor(() => expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Public brief"), { target: { value: programme.public_brief } });
  fireEvent.click(screen.getByRole("button", { name: "Preview finite public programme" }));
  await screen.findByLabelText("Exact programme review");
}
function acknowledge() {
  fireEvent.click(screen.getByLabelText("I reviewed this exact public brief and public-web search/read"));
  fireEvent.click(screen.getByLabelText("I reviewed this exact local artifact prefix"));
  fireEvent.click(screen.getByLabelText("I reviewed this daily schedule and expiry"));
}
describe("Goal programme cockpit journey", () => {
  beforeEach(() => {
    stored = []; previewed = programme;
    useQuestStore.setState({ updateGoal: vi.fn().mockResolvedValue(undefined), createGoal: vi.fn().mockResolvedValue(undefined) });
    fetchMock.mockReset().mockImplementation(async (url: string, init: RequestInit) => {
      if (url.endsWith("/preview")) return response({ programme: previewed, review_digest: previewed.review_digest, public_only: true, preview_only: true });
      if (url.endsWith("/accept")) { stored = [previewed]; return response(previewed); }
      if (url.endsWith("/pause") || url.endsWith("/revoke")) {
        stored = stored.map((p) => ({ ...p, state: url.endsWith("/pause") ? "paused" : "revoked" })); return response(stored[0]);
      }
      if (init.method === "GET") return response({ goal_id: goal.id, grant_revision: 2, programmes: stored });
      throw new Error("Unexpected contact");
    });
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => { vi.unstubAllGlobals(); });
  it.each(["search_captcha", "search_markup_drift"])("shows persisted %s without private content or replay", async search_blocked_reason => {
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url, init) => url.endsWith("/discovery") ? response({ goal_id: goal.id,
      current_day_only: true, no_learning: true, runs: [{ job_id: `goal-discovery:${"a".repeat(32)}`,
        programme_id: "b".repeat(32), goal_revision: 4, grant_revision: 3, occurrence_day: "2026-10-08",
        status: "blocked", deadline_at: "2026-10-08T12:05:00Z", external_effect_state: "settled",
        outstanding_held: true, accounting_liability: false, search_blocked_reason,
        outcome: null, no_learning: true, recovery: "Inspect the original occurrence; provider replay is forbidden." }] }) : base(url, init));
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Inspect discovery runs" }));
    expect(await screen.findByText(new RegExp(`Public search blocked: ${search_blocked_reason}`))).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Read selected discovery brief/ })).toBeDisabled();
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/brief"))).toBe(false);
    expect(fetchMock.mock.calls.filter(([url]) => url.endsWith("/discovery"))).toHaveLength(1);
  });
  it("does not ask about unsaved changes after the programme was accepted (#1378 review)", async () => {
    const onClose = vi.fn();
    render(<GoalForm goal={goal} onClose={onClose} />);
    await preview(); acknowledge();
    fireEvent.click(screen.getByRole("button", { name: "Accept reviewed finite programme" }));
    await waitFor(() => expect(screen.queryByLabelText("Exact programme review")).not.toBeInTheDocument());
    await screen.findByLabelText("Programme programme-1");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("does not ask when Cancel is clicked in the same moment the acceptance lands", async () => {
    // Hold the accept answer, then click Cancel right after the commit that
    // removes the review, before any later effect or render.
    let release!: () => void;
    const held = new Promise<void>((resolve) => { release = resolve; });
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url: string, init: RequestInit) => {
      if (url.endsWith("/accept")) await held;
      return base(url, init);
    });
    const onClose = vi.fn();
    render(<GoalForm goal={goal} onClose={onClose} />);
    await preview(); acknowledge();
    fireEvent.click(screen.getByRole("button", { name: "Accept reviewed finite programme" }));
    let clicked = false;
    const observer = new MutationObserver(() => {
      if (clicked || screen.queryByLabelText("Exact programme review")) return;
      clicked = true; observer.disconnect();
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    observer.observe(document.body, { childList: true, subtree: true });
    try {
      release();
      await waitFor(() => expect(clicked).toBe(true));
    } finally { observer.disconnect(); }
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("does not count a stored brief loaded to resume as an unsaved edit", async () => {
    stored = [{ ...programme, id: "zero", state: "paused", reason_code: "programme_paused_no_allowance",
      recovery: "Review a new programme revision before any new run.", budget: { max_inference_microusd: 0, max_outstanding_runs: 1 } }];
    const onClose = vi.fn();
    render(<GoalForm goal={goal} onClose={onClose} />);
    const row = await screen.findByLabelText("Programme zero");
    await waitFor(() => expect(within(row).getByRole("button", { name: "Resume programme 3" })).toBeEnabled());
    fireEvent.click(within(row).getByRole("button", { name: "Resume programme 3" }));
    expect(screen.getByLabelText("Public brief")).toHaveValue(programme.public_brief);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("still asks while a programme brief is typed but not accepted", async () => {
    const onClose = vi.fn();
    render(<GoalForm goal={goal} onClose={onClose} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeEnabled());
    fireEvent.change(screen.getByLabelText("Public brief"), { target: { value: "Something new" } });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("alertdialog", { name: "Discard unsaved changes?" })).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("shows blocked Cordis research runtime, planning and run reasons with recovery and no replay", async () => {
    const base = fetchMock.getMockImplementation()!;
    const recovery = "Restore the reviewed Cordis research runtime and its planning/source providers.";
    fetchMock.mockImplementation(async (url, init) => url.endsWith("/discovery") ? response({ goal_id: goal.id,
      current_day_only: true, no_learning: true,
      research_runtime: { state: "blocked", reason: "research_plan_provider_unavailable", recovery },
      planning: [{ job_id: `goal-discovery-plan:${"c".repeat(32)}`, discovery_job_id: `goal-discovery:${"c".repeat(32)}`,
        programme_id: "b".repeat(32), occurrence_day: "2026-10-15", status: "blocked",
        blocked_reason: "research_plan_provider_unavailable", recovery, no_learning: true }],
      runs: [{ job_id: `goal-discovery:${"a".repeat(32)}`,
        programme_id: "b".repeat(32), goal_revision: 4, grant_revision: 3, occurrence_day: "2026-10-14",
        status: "blocked", deadline_at: "2026-10-14T12:05:00Z", external_effect_state: "settled",
        outstanding_held: true, accounting_liability: false, research_blocked_reason: "source_format_provider_unavailable",
        outcome: null, no_learning: true, recovery: "Inspect the original occurrence; provider replay is forbidden." }] }) : base(url, init));
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Inspect discovery runs" }));
    expect(await screen.findByText(/Research runtime blocked: research_plan_provider_unavailable/)).toBeInTheDocument();
    expect(screen.getByText(/Research planning 2026-10-15 blocked: research_plan_provider_unavailable/)).toBeInTheDocument();
    expect(screen.getByText(/Research blocked: source_format_provider_unavailable/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Read selected discovery brief/ })).toBeDisabled();
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/brief"))).toBe(false);
  });
  it("keeps an unexpected research reason visible as a fixed code instead of hiding the history", async () => {
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url, init) => url.endsWith("/discovery") ? response({ goal_id: goal.id,
      current_day_only: true, no_learning: true, planning: [],
      research_runtime: { state: "blocked", reason: "research.Plan:x", recovery: "Restore the provider." },
      runs: [{ job_id: `goal-discovery:${"a".repeat(32)}`, programme_id: "b".repeat(32), goal_revision: 4, grant_revision: 3,
        occurrence_day: "2026-10-14", status: "blocked", deadline_at: "2026-10-14T12:05:00Z", external_effect_state: "settled",
        outstanding_held: true, accounting_liability: false, research_blocked_reason: "<b>child text</b>",
        outcome: null, no_learning: true, recovery: "Inspect the original occurrence; provider replay is forbidden." }] }) : base(url, init));
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Inspect discovery runs" }));
    expect(await screen.findByText(/Research runtime blocked: unrecognized_research_block\. Restore the provider\./)).toBeInTheDocument();
    expect(screen.getByText(/Research blocked: unrecognized_research_block/)).toBeInTheDocument();
    expect(screen.queryByText(/Discovery history incomplete/)).toBeNull();
    expect(document.body.textContent).not.toMatch(/child text|research\.Plan/);
  });
  it("shows the canonical untouched cancellation cause without offering replay or private read", async () => {
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url, init) => url.endsWith("/discovery") ? response({ goal_id: goal.id,
      current_day_only: true, no_learning: true, runs: [{ job_id: `goal-discovery:${"a".repeat(32)}`,
        programme_id: "b".repeat(32), goal_revision: 4, grant_revision: 3, occurrence_day: "2026-10-08",
        status: "cancelled", deadline_at: "2026-10-08T12:05:00Z", external_effect_state: "settled",
        outstanding_held: false, accounting_liability: false, denial_cause: "programme_unclaimed_original_revoked",
        outcome: null, no_learning: true, recovery: null }] }) : base(url, init));
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Inspect discovery runs" }));
    await screen.findByText(/Untouched occurrence cancelled: programme_unclaimed_original_revoked/);
    expect(screen.getByRole("button", { name: /Read selected discovery brief/ })).toBeDisabled();
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/brief"))).toBe(false);
  });
  it("shows retained Unknown independently of capacity and never reads a private brief automatically", async () => {
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url, init) => url.endsWith("/discovery") ? response({ goal_id: goal.id,
      current_day_only: true, no_learning: true, runs: [{ job_id: `goal-discovery:${"a".repeat(32)}`,
        programme_id: "b".repeat(32), goal_revision: 4, grant_revision: 3, occurrence_day: "2026-10-08",
        status: "running", deadline_at: "2026-10-08T12:05:00Z", external_effect_state: "unknown", outstanding_held: true,
        accounting_liability: true, outcome: null, no_learning: true, recovery: "Original contact unknown; no replay." }] }) : base(url, init));
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Inspect discovery runs" }));
    await screen.findByText(/External effect: unknown/);
    expect(screen.getByText("A provider request from this run has not finished: it is reserved or in flight, or held after a refused contact.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Read selected discovery brief/ })).toBeDisabled();
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/brief"))).toBe(false);
  });
  it("shows a finished run whose requests are not priced yet as closed, beside a held in-flight run (#1295, #1302)", async () => {
    // The server decides both fields: the backend discovery vertical's
    // ``completed_unpriced`` scenario proves an answered, unpriced run is
    // projected with outstanding_held and accounting_liability false. Here
    // the panel must keep the two runs apart, so a panel that ignored the
    // fields (or showed every run as held) fails.
    const base = fetchMock.getMockImplementation()!;
    const run = { programme_id: "b".repeat(32), goal_revision: 4, grant_revision: 3, occurrence_day: "2026-10-08",
      deadline_at: "2026-10-08T12:05:00Z", outcome: null, no_learning: true };
    fetchMock.mockImplementation(async (url, init) => url.endsWith("/discovery") ? response({ goal_id: goal.id,
      current_day_only: true, no_learning: true, runs: [
        { ...run, job_id: `goal-discovery:${"c".repeat(32)}`, status: "succeeded", external_effect_state: "settled",
          outstanding_held: false, accounting_liability: false, recovery: null },
        { ...run, job_id: `goal-discovery:${"d".repeat(32)}`, status: "running", external_effect_state: "unknown",
          outstanding_held: true, accounting_liability: true, recovery: "Original contact unknown; no replay." }] }) : base(url, init));
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Inspect discovery runs" }));
    expect(await screen.findByText(/External effect: settled · Occurrence closed/)).toBeInTheDocument();
    expect(screen.getByText(/External effect: unknown · Outstanding occurrence held/)).toBeInTheDocument();
    expect(screen.getAllByText(/has not finished/)).toHaveLength(1);
  });
  it("reads only an explicitly selected completed cited local brief with escaped text", async () => {
    const base = fetchMock.getMockImplementation()!;
    const job = `goal-discovery:${"a".repeat(32)}`;
    fetchMock.mockImplementation(async (url, init) => {
      if (url.endsWith("/discovery")) return response({ goal_id: goal.id, current_day_only: true, no_learning: true,
        runs: [{ job_id: job, programme_id: "b".repeat(32), goal_revision: 4, grant_revision: 3,
          occurrence_day: "2026-10-08", status: "succeeded", deadline_at: "2026-10-08T12:05:00Z",
          external_effect_state: "settled", outstanding_held: false, accounting_liability: false,
          outcome: { state: "findings", coverage: "partial", freshness: "current", no_learning: true }, no_learning: true, recovery: null }] });
      if (url.endsWith("/brief")) return response({ job_id: job, programme_id: "b".repeat(32), physical_readback: true,
        no_learning: true, brief: { findings: ["<script>private readback text</script>"], citations: [], uncertainties: [],
          prepared_artifact_refs: [], proposed_next_steps: [], coverage: { status: "partial", no_learning: true } } });
      return base(url, init);
    });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Inspect discovery runs" }));
    const selected = await screen.findByRole("button", { name: /Read selected discovery brief/ });
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/brief"))).toBe(false);
    fireEvent.click(selected);
    const readback = await screen.findByLabelText("Discovery brief physical readback");
    expect(readback).toHaveTextContent("<script>private readback text</script>");
    expect(readback.querySelector("script")).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => url.endsWith("/brief"))).toHaveLength(1);
  });
  it("configures from the actual GoalForm without private egress and accepts only three explicit acknowledgments", async () => {
    renderEditor();
    expect(screen.getByLabelText("Public brief")).toHaveValue("");
    await preview();
    const review = screen.getByLabelText("Exact programme review");
    expect(review).toHaveTextContent(programme.artifact_prefix);
    expect(review).toHaveTextContent("grant revision 3");
    expect(screen.getByRole("button", { name: "Accept reviewed finite programme" })).toBeDisabled();
    acknowledge();
    fireEvent.click(screen.getByRole("button", { name: "Accept reviewed finite programme" }));
    await screen.findByLabelText("Programme programme-1");
    const previewCall = fetchMock.mock.calls.find(([url]) => url.endsWith("/preview"))!;
    const body = JSON.parse(previewCall[1].body);
    expect(body).toEqual({ expected_goal_revision: 4, expected_grant_revision: 2, public_brief: programme.public_brief,
      duration_days: 7, budget: { max_outstanding_runs: 1 }, cadence: "daily", notification_limits: { per_day: 0 } });
    expect(body.budget).not.toHaveProperty("max_inference_microusd");
    expect(screen.queryByLabelText(/Inference ceiling/)).toBeNull();
    const acceptCall = fetchMock.mock.calls.find(([url]) => url.endsWith("/accept"))!;
    expect(JSON.parse(acceptCall[1].body)).toEqual({ ...body, review_digest: programme.review_digest,
      public_web_acknowledged: true, local_artifacts_acknowledged: true, inference_ceiling_acknowledged: true });
    expect(JSON.stringify(fetchMock.mock.calls)).not.toContain(goal.description);
    expect(JSON.stringify(fetchMock.mock.calls)).not.toContain(goal.title);
    expect(previewCall[1].credentials).toBe("include");
  });
  it("invalidates reviewed authority when the public draft changes", async () => {
    renderEditor(); await preview(); acknowledge();
    fireEvent.change(screen.getByLabelText("Public brief"), { target: { value: "Changed public scope" } });
    expect(screen.queryByLabelText("Exact programme review")).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/accept"))).toBe(false);
  });
  it("discloses changed-brief preview pause before action and shows the server-confirmed effect", async () => {
    stored = [{ ...programme, id: "old-programme", state: "active" }];
    const normal = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url, init) => {
      if (url.endsWith("/preview")) {
        stored = [{ ...stored[0], state: "paused", reason_code: "programme_public_brief_changed" }];
        return response({ programme: previewed, review_digest: previewed.review_digest,
          public_only: true, preview_only: true, paused_programme_ids: ["old-programme"] });
      }
      return normal(url, init);
    });
    renderEditor();
    expect(screen.getByText(/clicking Preview immediately pauses previous programmes/)).toHaveTextContent("Abandoning this review will not resume them");
    await preview();
    expect(screen.getByLabelText("Exact programme review")).toHaveTextContent("Changed-brief preview paused these previous programmes: old-programme");
    await waitFor(() => expect(screen.getByLabelText("Programme old-programme")).toHaveTextContent("paused"));
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/accept"))).toBe(false);
  });
  it("blocks programme review while a private Goal draft is unsaved", async () => {
    renderEditor(); await preview(); acknowledge();
    fireEvent.change(screen.getByPlaceholderText("Priority title"), { target: { value: "Private edited title" } });
    expect(screen.queryByLabelText("Exact programme review")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeDisabled();
    expect(screen.getByText(/Save and reopen your changed priority/)).toBeInTheDocument();
  });
  it("rejects duration and notification overflow without server contact", async () => {
    renderEditor(); await waitFor(() => expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeEnabled());
    fireEvent.change(screen.getByLabelText("Public brief"), { target: { value: "Public" } });
    fireEvent.change(screen.getByLabelText("Programme duration (days)"), { target: { value: "8" } });
    fireEvent.click(screen.getByRole("button", { name: "Preview finite public programme" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("1–7 days");
    fireEvent.change(screen.getByLabelText("Programme duration (days)"), { target: { value: "7" } });
    fireEvent.change(screen.getByLabelText("Programme notifications per day"), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Preview finite public programme" }));
    expect(fetchMock.mock.calls.every(([, init]) => init.method === "GET")).toBe(true);
  });
  it("accepts a legacy programme that still carries a dollar allowance without displaying it", async () => {
    stored = [{ ...programme, budget: { max_inference_microusd: 1000, max_outstanding_runs: 1 } }];
    renderEditor();
    const row = await screen.findByLabelText("Programme programme-1");
    expect(row).not.toHaveTextContent("1000");
    expect(screen.queryByRole("alert")).toBeNull();
  });
  it("shows the zero-allowance paused note and resumes by reviewing the same public brief", async () => {
    stored = [{ ...programme, id: "zero", state: "paused", reason_code: "programme_paused_no_allowance",
      recovery: "Review a new programme revision before any new run.", budget: { max_inference_microusd: 0, max_outstanding_runs: 1 } }];
    previewed = { ...programme, grant_revision: 3 };
    renderEditor();
    const row = await screen.findByLabelText("Programme zero");
    expect(within(row).getByRole("status")).toHaveTextContent("Paused: it had no inference allowance. Resume it to run.");
    expect(row).not.toHaveTextContent("programme_paused_no_allowance");
    await waitFor(() => expect(within(row).getByRole("button", { name: "Resume programme 3" })).toBeEnabled());
    fireEvent.click(within(row).getByRole("button", { name: "Resume programme 3" }));
    expect(screen.getByLabelText("Public brief")).toHaveValue(programme.public_brief);
    expect(screen.getByText(/Resuming programme 3/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Preview finite public programme" }));
    await screen.findByLabelText("Exact programme review");
    acknowledge();
    fireEvent.click(screen.getByRole("button", { name: "Accept reviewed finite programme" }));
    await screen.findByLabelText("Programme programme-1");
    const body = JSON.parse(fetchMock.mock.calls.find(([url]) => url.endsWith("/preview"))![1].body);
    expect(body.public_brief).toBe(programme.public_brief);
    expect(body.budget).toEqual({ max_outstanding_runs: 1 });
  });
  it("offers Resume only for paused programmes", async () => {
    stored = [programme];
    renderEditor(); await screen.findByLabelText("Programme programme-1");
    expect(screen.queryByRole("button", { name: /Resume programme/ })).toBeNull();
  });
  it("shows configured blocked recovery and retained history for all terminal states", async () => {
    stored = ["blocked", "paused", "revoked", "review_due"].map((state, index) => ({ ...programme, id: `p-${state}`, grant_revision: index + 1,
      state: state as GoalProgramme["state"], reason_code: state === "blocked" ? "programme_budget_missing" : null,
      recovery: state === "blocked" ? "Configure the governed route and finite budget, then review a new programme." : "Review a new programme revision." }));
    renderEditor();
    const blocked = await screen.findByLabelText("Programme p-blocked");
    expect(blocked).toHaveTextContent("programme_budget_missing");
    expect(blocked).toHaveTextContent("Configure the governed route and finite budget");
    for (const state of ["blocked", "paused", "revoked", "review_due"]) expect(screen.getByLabelText(`Programme p-${state}`)).toHaveTextContent("History and existing liabilities remain retained");
    expect(within(screen.getByLabelText("Programme p-revoked")).getByRole("button", { name: "Revoke programme 3" })).toBeDisabled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
  it("requires fresh explicit recovery solely for exact old programme revoke and never renews", async () => {
    stored = [programme];
    const normal = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url, init) => {
      if (url.endsWith("/revoke") && !JSON.parse(init.body).recover_owner_acknowledged) return response({ detail: { code: "programme_owner_recovery_required" } }, 403);
      return normal(url, init);
    });
    renderEditor(); await screen.findByLabelText("Programme programme-1");
    fireEvent.click(screen.getByRole("button", { name: "Revoke programme 3" }));
    await screen.findByText(/A fresh login needs explicit owner recovery/);
    expect(screen.getByRole("button", { name: "Confirm recovered revoke" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText("I acknowledge recovery for this exact old programme control"));
    fireEvent.click(screen.getByRole("button", { name: "Confirm recovered revoke" }));
    await waitFor(() => expect(screen.getByLabelText("Programme programme-1")).toHaveTextContent("revoked"));
    const calls = fetchMock.mock.calls.filter(([url]) => url.endsWith("/revoke"));
    expect(JSON.parse(calls[0][1].body)).toEqual({ expected_grant_revision: 3, recover_owner_acknowledged: false });
    expect(JSON.parse(calls[1][1].body)).toEqual({ expected_grant_revision: 3, recover_owner_acknowledged: true });
    expect(fetchMock.mock.calls.every(([url]) => !url.endsWith("/preview") && !url.endsWith("/accept"))).toBe(true);
  });
  it("discards an in-flight preview after a changed draft", async () => {
    let resolve!: (value: unknown) => void;
    fetchMock.mockImplementation(async (url) => url.endsWith("/preview") ? new Promise((done) => { resolve = done; })
      : response({ goal_id: goal.id, grant_revision: 2, programmes: [] }));
    render(<GoalProgrammePanel goal={goal} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeEnabled());
    fireEvent.change(screen.getByLabelText("Public brief"), { target: { value: programme.public_brief } });
    fireEvent.click(screen.getByRole("button", { name: "Preview finite public programme" }));
    fireEvent.change(screen.getByLabelText("Public brief"), { target: { value: "Different scope" } });
    resolve(response({ programme, review_digest: programme.review_digest, public_only: true, preview_only: true }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeEnabled());
    expect(screen.queryByLabelText("Exact programme review")).not.toBeInTheDocument();
  });
  it("fails closed on mismatched preview binding", async () => {
    previewed = { ...programme, goal_revision: 5 };
    renderEditor();
    await waitFor(() => expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeEnabled());
    fireEvent.change(screen.getByLabelText("Public brief"), { target: { value: programme.public_brief } });
    fireEvent.click(screen.getByRole("button", { name: "Preview finite public programme" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Programme review binding mismatch");
    expect(screen.queryByLabelText("Exact programme review")).not.toBeInTheDocument();
  });
  it("fails closed on incomplete programme metadata without rendering unsafe controls", async () => {
    fetchMock.mockResolvedValue(response({ goal_id: goal.id, grant_revision: 2, programmes: [{ id: "invalid" }] }));
    renderEditor();
    expect(await screen.findByRole("alert")).toHaveTextContent("Programme metadata unavailable");
    expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeDisabled();
    expect(screen.queryByLabelText("Programme invalid")).not.toBeInTheDocument();
  });
  it("retains history through metadata failure and does not reuse a rejected acceptance", async () => {
    stored = [programme]; renderEditor(); await preview(); acknowledge();
    fetchMock.mockResolvedValueOnce(response({ detail: { code: "programme_revision_stale" } }, 409));
    fireEvent.click(screen.getByRole("button", { name: "Accept reviewed finite programme" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("programme_revision_stale");
    expect(screen.queryByLabelText("Exact programme review")).not.toBeInTheDocument();
    fetchMock.mockRejectedValueOnce(new Error("metadata unavailable"));
    fireEvent.click(screen.getByRole("button", { name: "Reload programmes" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Retained history remains visible"));
    expect(screen.getByLabelText("Programme programme-1")).toBeInTheDocument();
  });
  it("opens only the exact Home programme and never substitutes an unrelated generation", async () => { stored = [programme, { ...programme, id: "other", grant_revision: 4 }]; render(<GoalProgrammePanel goal={goal} focusProgrammeId="programme-1" />); await screen.findByLabelText("Programme programme-1"); expect(screen.queryByLabelText("Programme other")).not.toBeInTheDocument(); });
  it("shows the exact missing Home programme as unavailable even when other generations exist", async () => { stored = [programme]; render(<GoalProgrammePanel goal={goal} focusProgrammeId="missing-original" />); await screen.findByText(/exact Home programme is unavailable/); expect(screen.queryByLabelText("Programme programme-1")).not.toBeInTheDocument(); });
  it("does not expose mutation controls as ready for recovered Goal history", async () => { stored = [programme]; render(<GoalProgrammePanel goal={{ ...goal, ownership_access: "recovered_read_only" }} focusProgrammeId="programme-1" />); await screen.findByLabelText("Programme programme-1"); expect(screen.getByRole("button", { name: "Preview finite public programme" })).toBeDisabled(); expect(screen.getByRole("button", { name: "Pause programme 3" })).toBeDisabled(); expect(screen.getByRole("button", { name: "Revoke programme 3" })).toBeDisabled(); });

});
