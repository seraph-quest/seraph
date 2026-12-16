import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { normalizeModelFabricSettings } from "../../lib/modelFabric";
import type { ModelFabricSettingsStatus } from "../../lib/modelFabric";
import { appEventBus } from "../../lib/appEventBus";
import { SETTINGS_OPEN_SECTION_EVENT } from "../../lib/settingsNavigation";
import { MemorySearchRow, ModelTab, ScreenshotAnalysisRow, VISION_CHECKS, memoryRowState, screenshotRowState } from "./ModelTab";
import type { ArtifactSettingsSource } from "./settingsData";

// #1280 PR 3: the Model tab's two rows under the Model card. Synthetic
// settings only; NEAR is never contacted.

const TEXT_OK = "I understand NEAR sees these requests as plain text: no end-to-end encryption, and Seraph does not verify NEAR's secure hardware.";
const SCREENSHOT_OK = "I agree to send my screenshots to NEAR for analysis. This is separate from the chat OK.";
const VISION_MODEL = "Qwen/Qwen3-VL-30B-A3B-Instruct";

type Raw = Record<string, unknown>;
function rawSlot(overrides: Raw = {}): Raw {
  return {
    model_id: VISION_MODEL, enabled: true, max_input_tokens: 16384, max_output_tokens: 2048, timeout_seconds: 30,
    temperature: null, catalog_ttl_hours: 24, consent_current: true, status: "ready", reason_code: null,
    catalog_receipt: { model_id: VISION_MODEL, outcome: "passed", checked_at_iso: "2026-11-18T10:00:00+00:00", reason_code: null, required_cost_microusd: 20_000 },
    catalog_receipt_current: true, tee_hosted_per_catalog: true, tee_hosting_label: "TEE-hosted per NEAR catalog",
    capability_check_timeout_seconds: 46, ...overrides,
  };
}
function raw({ vision = rawSlot(), embedding = null, index = null, near = {}, top = {} }: { vision?: Raw | null; embedding?: Raw | null; index?: Raw | null; near?: Raw; top?: Raw } = {}): Raw {
  return {
    schema_version: "seraph.model-fabric.settings.v1", status: "ready", error_code: null, configuration_status: "ready",
    egress_revision: 8, egress_revoked: false,
    near_tee: { configured: true, status: "ready", reason_code: null, key_present: true, credential_fingerprint: "553c52e01ac7",
      tee_verified: false, e2ee: false, slots: { text: null, vision, embedding }, embedding_index: index, ...near },
    ...top,
  };
}
const settingsOf = (value: Raw) => normalizeModelFabricSettings(value) as ModelFabricSettingsStatus;
const ON = { analysis_enabled: true, provider: "near_tee" };
const OFF = { analysis_enabled: false, provider: "" };

afterEach(() => { vi.unstubAllGlobals(); window.localStorage.clear(); });

function renderRow(settings: ModelFabricSettingsStatus | null, screen: typeof ON | null = ON, source: ArtifactSettingsSource = "full", extra: Raw = {}) {
  const props = {
    screen, source, settings, stale: false, savingScreen: false,
    onSave: vi.fn(async (_payload: Record<string, unknown>) => settingsOf(raw({ top: { egress_revision: 10 } }))),
    onSettings: vi.fn(), onScreenPatch: vi.fn(async (_patch: Record<string, unknown>) => true), onRefresh: vi.fn(async () => {}),
    ...extra,
  };
  return { ...render(<ScreenshotAnalysisRow {...props} />), props };
}
const row = (name: string) => screen.getByRole("region", { name });
const rowStatus = (name: string) => within(row(name)).getAllByRole("status")[0];

describe("screenshotRowState", () => {
  it.each([
    ["loading", null, ON, "full"],
    ["loading", raw(), ON, "fallback"],
    ["unreadable", raw({ top: { configuration_status: "degraded" } }), ON, "full"],
    ["off", raw({ top: { configuration_status: "missing" }, near: { key_present: false }, vision: null }), OFF, "full"],
    ["off", raw(), OFF, "full"],
    ["off", raw(), { analysis_enabled: true, provider: "openrouter" }, "screen"],
    ["missing_key", raw({ near: { key_present: false } }), ON, "full"],
    ["needs_ok", raw({ vision: null }), ON, "full"],
    ["needs_ok", raw({ vision: rawSlot({ consent_current: false }) }), ON, "full"],
    ["needs_ok", raw({ top: { egress_revoked: true } }), ON, "full"],
    ["needs_test", raw({ vision: rawSlot({ catalog_receipt_current: false }) }), ON, "full"],
    ["needs_test", raw({ vision: rawSlot({ status: "blocked", reason_code: "proof_missing:vision" }) }), ON, "full"],
    ["blocked", raw({ vision: rawSlot({ status: "blocked", reason_code: "near_tee_model_not_ready" }) }), ON, "full"],
    ["on", raw(), ON, "full"],
  ] as const)("%s", (expected, value, screenSettings, source) => {
    expect(screenshotRowState(screenSettings, source, value ? settingsOf(value) : null)).toBe(expected);
  });
});

describe("ScreenshotAnalysisRow", () => {
  it("turns on only after both OKs, sends them once, and runs no paid check", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(raw({ top: { egress_revision: 11 } })), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const { props } = renderRow(settingsOf(raw({ vision: null })), OFF);
    expect(rowStatus("Screenshot analysis")).toHaveTextContent("Off.");
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    const allow = screen.getByRole("button", { name: "Allow and turn on" });
    const textBox = screen.getByLabelText(TEXT_OK);
    const shotBox = screen.getByLabelText(SCREENSHOT_OK);
    expect(textBox).not.toBeChecked();
    expect(shotBox).not.toBeChecked();
    expect(allow).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Screenshot model"), { target: { value: VISION_MODEL } });
    fireEvent.click(textBox);
    expect(allow).toBeDisabled();
    fireEvent.click(shotBox);
    expect(allow).toBeEnabled();
    fireEvent.click(allow);

    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    expect(props.onSave).toHaveBeenCalledTimes(1);
    const payload = props.onSave.mock.calls[0][0] as { expected_policy_revision: number; near_tee: Raw };
    expect(payload.expected_policy_revision).toBe(8);
    expect(payload.near_tee).not.toHaveProperty("api_key");
    expect((payload.near_tee.slots as Raw).vision).toMatchObject({
      model_id: VISION_MODEL, enabled: true, plaintext_provider_egress_acknowledged: true, screenshot_plaintext_egress_acknowledged: true,
    });
    expect(Object.keys(payload.near_tee.slots as Raw)).toEqual(["vision"]);
    expect(props.onScreenPatch).toHaveBeenCalledWith({ enabled: true, provider: "near_tee" });
    // Only the free catalog check, bound to the new revision; no capability check.
    const urls = fetchMock.mock.calls.map((call) => String((call as unknown[])[0]));
    expect(urls).toHaveLength(1);
    expect(urls[0]).toContain("/api/settings/model-fabric/near-tee/catalog-check");
    expect(JSON.parse(String(((fetchMock.mock.calls[0] as unknown[])[1] as RequestInit).body))).toEqual({ expected_policy_revision: 10 });
    // The ticks never outlive the save.
    expect(screen.queryByLabelText(TEXT_OK)).not.toBeInTheDocument();
  });

  it("keeps the analysis switch off when the slot save is refused", async () => {
    vi.stubGlobal("fetch", vi.fn());
    const { props } = renderRow(settingsOf(raw({ vision: rawSlot({ consent_current: false }) })), ON, "full", {
      onSave: vi.fn(async () => { throw new Error("Request failed: 409 · egress_revision_conflict"); }),
    });
    expect(rowStatus("Screenshot analysis")).toHaveTextContent("Paused. Screenshot analysis needs your OK.");
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    // A stored model needs no picker.
    expect(screen.queryByLabelText("Screenshot model")).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(TEXT_OK));
    fireEvent.click(screen.getByLabelText(SCREENSHOT_OK));
    fireEvent.click(screen.getByRole("button", { name: "Allow and turn on" }));
    expect(await screen.findByTestId("screenshot-row-failure")).toHaveTextContent("egress_revision_conflict");
    expect(props.onScreenPatch).not.toHaveBeenCalled();
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it("re-enables analysis on a consented slot without asking again", async () => {
    vi.stubGlobal("fetch", vi.fn());
    const { props } = renderRow(settingsOf(raw()), OFF);
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(props.onScreenPatch).toHaveBeenCalledWith({ enabled: true, provider: "near_tee" }));
    expect(props.onSave).not.toHaveBeenCalled();
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it("shows the cost of the test before running it, and only on click", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ outcome: "passed", error_code: null }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    renderRow(settingsOf(raw({ vision: rawSlot({ status: "blocked", reason_code: "proof_missing:vision" }) })));
    expect(rowStatus("Screenshot analysis")).toHaveTextContent("One quick test left.");
    expect(screen.getByTestId("screenshot-row-cost")).toHaveTextContent(`It sends ${VISION_CHECKS.length} tiny paid requests to NEAR, about $0.08 in total.`);
    expect(fetchMock).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Run test" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(VISION_CHECKS.length));
    const capabilities = fetchMock.mock.calls.map((call) => JSON.parse(String(((call as unknown[])[1] as RequestInit).body)).capability);
    expect(capabilities).toEqual([...VISION_CHECKS]);
  });

  it("turns analysis off without touching consent", async () => {
    vi.stubGlobal("fetch", vi.fn());
    const { props } = renderRow(settingsOf(raw()));
    expect(rowStatus("Screenshot analysis")).toHaveTextContent("On.");
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
    await waitFor(() => expect(props.onScreenPatch).toHaveBeenCalledWith({ enabled: false }));
    expect(props.onSave).not.toHaveBeenCalled();
  });

  it("does not read placeholder screen settings as truth", () => {
    renderRow(settingsOf(raw()), ON, "fallback");
    expect(rowStatus("Screenshot analysis")).toHaveTextContent("Checking screenshot analysis…");
    expect(within(row("Screenshot analysis")).queryByRole("button")).not.toBeInTheDocument();
  });
});

describe("Memory search row", () => {
  const gated = { enabled: false, consent_current: false, status: "blocked", reason_code: "near_tee_embedding_evidence_required", evidence_required: true, model_id: "Qwen/Qwen3-Embedding-0.6B", max_output_tokens: 1, max_batch_size: 16 };

  it.each([
    ["loading", null],
    // A near_tee block the cockpit cannot read (here: it claims TEE verification).
    ["unreadable", raw({ near: { tee_verified: true } })],
    ["no_model", raw()],
    ["no_model", raw({ embedding: rawSlot(gated) })],
    ["not_indexed", raw({ embedding: rawSlot({ model_id: "Qwen/Qwen3-Embedding-0.6B" }), index: { recall_mode: "lexical", index_complete: false, slot_reason_code: null } })],
    ["on", raw({ index: { recall_mode: "semantic", index_complete: true, slot_reason_code: null } })],
  ] as const)("%s", (expected, value) => {
    expect(memoryRowState(value ? settingsOf(value) : null)).toBe(expected);
  });

  it("says plainly that there is no embedding model, with no control that pretends to fix it", () => {
    const opened = vi.fn();
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, opened);
    try {
      render(<MemorySearchRow settings={settingsOf(raw({ embedding: rawSlot(gated), index: { recall_mode: "lexical", slot_reason_code: "near_tee_embedding_evidence_required" } }))} />);
      expect(rowStatus("Memory search")).toHaveTextContent("Off. There is no embedding model to use right now.");
      expect(row("Memory search")).toHaveTextContent("Memory search matches words, not meaning.");
      expect(row("Memory search")).toHaveTextContent("There is nothing to turn on yet.");
      const buttons = within(row("Memory search")).getAllByRole("button");
      expect(buttons.map((button) => button.textContent)).toEqual(["Details"]);
      expect(within(row("Memory search")).queryByRole("checkbox")).not.toBeInTheDocument();
      fireEvent.click(buttons[0]);
      expect(opened).toHaveBeenCalledWith({ section: "near-slots" });
    } finally {
      appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, opened);
    }
  });
});

describe("ModelTab", () => {
  it("shows the card and two rows, and none of the raw output that moved to Diagnostics", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/settings/model-fabric")) return new Response(JSON.stringify(raw()), { status: 200 });
      if (url.includes("/api/runtime/status")) return new Response(JSON.stringify({ cordis_runtime: { state: "blocked" }, effective_runtime: { inference_ready: false } }), { status: 200 });
      return new Response("{}", { status: 503 });
    }));
    await act(async () => { render(<ModelTab />); });
    expect(screen.getByRole("region", { name: "Model card" })).toBeInTheDocument();
    expect(row("Screenshot analysis")).toBeInTheDocument();
    const memoryOptional = screen.getByTestId("model-tab-memory-optional") as HTMLDetailsElement;
    expect(memoryOptional.open).toBe(false);
    expect(row("Memory search")).toBeInTheDocument();
    // ADR-040: "Where models run" sits on the Model tab, NEAR AI by default.
    expect(row("Where models run")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Text: NEAR AI" })).toBeChecked();
    expect(screen.queryByRole("region", { name: "Budget" })).not.toBeInTheDocument();
    for (const moved of ["Advanced and diagnostics", "Model fabric", "Screenshot Folder", "End-of-day reports", "Cordis runtime host"]) {
      expect(screen.queryByText(moved)).not.toBeInTheDocument();
    }
    expect(screen.queryByTestId("settings-advanced")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("OpenRouter text model ID")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "NEAR TEE settings" })).not.toBeInTheDocument();
  });
});

// ADR-040 PR 4: the rows follow the slot when it runs on the operator's own server.
describe("Rows for slots on your own server", () => {
  const SHOT_LABEL = "Your own server — screenshots are sent unencrypted to gpu-host";
  const MEMORY_LABEL = "Your own server — memory text is sent unencrypted to gpu-host";
  const ownSlot = (overrides: Raw = {}): Raw => ({
    model_id: "qwen3-vl", max_input_tokens: 16384, max_output_tokens: 2048, enabled: true, timeout_seconds: 120, temperature: null,
    provider: "own_server", status: "ready", reason_code: null, reason_label: null, consent_current: true, label: SHOT_LABEL,
    ...overrides,
  });
  const embedding = (overrides: Raw = {}): Raw => ownSlot({ model_id: "bge-m3", max_input_tokens: 8192, max_output_tokens: 1,
    label: MEMORY_LABEL, max_batch_size: 16, test: { dimension: 1024, checked_at: "2026-12-09T12:00:00+00:00", response_model: null },
    test_required: false, ...overrides });
  const index = (overrides: Raw = {}): Raw => ({ provider: "own_server", recall_mode: "lexical", index_complete: false, slot_reason_code: null,
    measured_dimension: 1024, max_items: 5000, job: null,
    destination: { provider: "own_server", host: "gpu-host", endpoint_revision: 2, id: "own_server:2:abcdef", label: MEMORY_LABEL },
    ...overrides });
  function withOwn({ vision = ownSlot(), memory = embedding(), idx = index(), top = {} }: { vision?: Raw | null; memory?: Raw | null; idx?: Raw | null; top?: Raw } = {}): Raw {
    const slots: Raw = {};
    if (vision) slots.vision = vision;
    if (memory) slots.embedding = memory;
    return raw({ vision: null, top: { own_server: {
      status: "ready", reason_code: null, reason_label: null, base_url: "http://gpu-host:18081/v1", host: "gpu-host", scheme: "http",
      label: "Your own server — text is sent unencrypted to gpu-host", key_present: false, credential_fingerprint: null,
      slot_providers: { text: "near_tee", vision: vision ? "own_server" : "near_tee", embedding: memory ? "own_server" : "near_tee" },
      slots, endpoint: null, cost_label: "No charge — this is your own server.", embedding_index: memory ? idx : null,
    }, ...top } });
  }
  const OWN_ON = { analysis_enabled: true, provider: "own_server" };

  it.each([
    ["off", withOwn(), OFF],
    ["on", withOwn(), OWN_ON],
    // A stored "near_tee" also means "analyse on the vision slot".
    ["on", withOwn(), ON],
    ["needs_ok", withOwn({ vision: ownSlot({ consent_current: false, status: "blocked", reason_code: "own_server_purpose_consent_required" }) }), OWN_ON],
    ["needs_ok", withOwn({ vision: ownSlot({ enabled: false }) }), OWN_ON],
    ["blocked", withOwn({ vision: ownSlot({ status: "blocked", reason_code: "own_server_unreachable" }) }), OWN_ON],
    ["unreadable", withOwn({ top: { configuration_status: "degraded" } }), OWN_ON],
  ] as const)("screenshot state %s", (expected, value, screenSettings) => {
    expect(screenshotRowState(screenSettings, "full", settingsOf(value))).toBe(expected);
  });

  it("treats configuration_status='missing' on a fresh workspace as unconfigured, not unreadable", () => {
    const fresh = settingsOf(raw({ top: { configuration_status: "missing" }, near: { key_present: false }, vision: null }));
    expect(screenshotRowState(OFF, "full", fresh)).toBe("off");
    expect(memoryRowState(fresh)).toBe("no_model");
  });

  it("turns screenshot analysis on for the own server without any NEAR consent or check", async () => {
    vi.stubGlobal("fetch", vi.fn());
    const { props } = renderRow(settingsOf(withOwn()), OFF as typeof ON);
    expect(rowStatus("Screenshot analysis")).toHaveTextContent("Off.");
    expect(screen.queryByLabelText(TEXT_OK)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(props.onScreenPatch).toHaveBeenCalledWith({ enabled: true, provider: "own_server" }));
    expect(props.onSave).not.toHaveBeenCalled();
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it("says screenshots are analysed on the own server, at no charge, and never mentions NEAR", () => {
    renderRow(settingsOf(withOwn()), OWN_ON as typeof ON);
    expect(rowStatus("Screenshot analysis")).toHaveTextContent("On.");
    expect(row("Screenshot analysis")).toHaveTextContent("Screenshots are analysed by qwen3-vl on your own server at gpu-host. No charge — this is your own server.");
    expect(row("Screenshot analysis").textContent).not.toMatch(/NEAR|private|local-only|confidential|verified/);
    expect(screen.getByRole("button", { name: "Turn off" })).toBeEnabled();
  });

  it("points at the server settings when screenshots need the operator's OK", () => {
    const scroll = vi.fn();
    const target = document.createElement("div");
    target.id = "settings-own-server";
    target.scrollIntoView = scroll;
    document.body.appendChild(target);
    try {
      renderRow(settingsOf(withOwn({ vision: ownSlot({ consent_current: false }) })), OWN_ON as typeof ON);
      expect(rowStatus("Screenshot analysis")).toHaveTextContent("Paused. Screenshots on your own server need your OK.");
      expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Open server settings" }));
      expect(scroll).toHaveBeenCalled();
    } finally { target.remove(); }
  });

  it("shows why screenshots on the own server are blocked, with no fallback to NEAR", () => {
    renderRow(settingsOf(withOwn({ vision: ownSlot({ status: "blocked", reason_code: "own_server_unreachable" }) })), OWN_ON as typeof ON);
    expect(rowStatus("Screenshot analysis")).toHaveTextContent("Screenshot analysis is blocked.");
    expect(row("Screenshot analysis")).toHaveTextContent("Your own server at gpu-host did not answer.");
  });

  it.each([
    ["needs_ok", withOwn({ memory: embedding({ consent_current: false }) })],
    ["needs_test", withOwn({ memory: embedding({ status: "blocked", test: null, test_required: true, reason_code: "own_server_embedding_test_required" }) })],
    ["blocked", withOwn({ memory: embedding({ status: "blocked", reason_code: "own_server_unreachable" }) })],
    ["not_indexed", withOwn()],
    ["not_indexed", withOwn({ idx: index({ recall_mode: "semantic", index_complete: false }) })],
    ["on", withOwn({ idx: index({ recall_mode: "semantic", index_complete: true }) })],
  ] as const)("memory state %s", (expected, value) => {
    expect(memoryRowState(settingsOf(value))).toBe(expected);
  });

  it("says memory search needs a Test on the own server, never NEAR's gated wording", () => {
    render(<MemorySearchRow settings={settingsOf(withOwn({ memory: embedding({ status: "blocked", test: null, test_required: true,
      reason_code: "own_server_embedding_test_required" }) }))} />);
    expect(rowStatus("Memory search")).toHaveTextContent("One Test left.");
    expect(row("Memory search")).toHaveTextContent("Run Test for memory search on your own server at gpu-host in Settings → Model");
    expect(row("Memory search")).toHaveTextContent("memory search matches words, not meaning.");
    expect(row("Memory search").textContent).not.toMatch(/NEAR|nothing to turn on/);
    expect(within(row("Memory search")).getByRole("button", { name: "Open server settings" })).toBeInTheDocument();
  });

  it("says memories are not indexed yet until the own-server index is complete, then on", () => {
    const { unmount } = render(<MemorySearchRow settings={settingsOf(withOwn())} />);
    expect(rowStatus("Memory search")).toHaveTextContent("Off. Your memories aren't indexed on your own server yet.");
    expect(row("Memory search")).toHaveTextContent("memory search matches words, not meaning.");
    unmount();
    render(<MemorySearchRow settings={settingsOf(withOwn({ idx: index({ recall_mode: "semantic", index_complete: true }) }))} />);
    expect(rowStatus("Memory search")).toHaveTextContent("On.");
    expect(row("Memory search")).toHaveTextContent("Memory search finds notes by meaning, using your own server at gpu-host.");
  });
});
