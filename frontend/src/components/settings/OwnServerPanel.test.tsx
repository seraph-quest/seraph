import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { normalizeModelFabricSettings } from "../../lib/modelFabric";
import type { ModelFabricSettingsStatus } from "../../lib/modelFabric";
import { OWN_SERVER_TIMEOUT_NOTE, OwnServerPanel } from "./OwnServerPanel";

// ADR-040 (#1452 PR 3): "Where models run" and the own-server text slot.
// fetch is mocked; no server (and no model) is ever contacted.

const URL_HTTP = "http://gpu-host:18081/v1";
const HTTP_LABEL = "Your own server — text is sent unencrypted to gpu-host";
const HTTPS_LABEL = "Your own server — text is sent over HTTPS to gpu-host";
const CONSENT = `${HTTP_LABEL}. I allow this for text.`;

type Raw = Record<string, unknown>;
const ownSlot = (overrides: Raw = {}): Raw => ({
  model_id: "qwen3-32b", max_input_tokens: 32768, max_output_tokens: 2048, enabled: true, timeout_seconds: 120,
  temperature: null, provider: "own_server", profile_id: "own_server.text", status: "ready", reason_code: null,
  reason_label: null, consent_current: true, label: HTTP_LABEL, ...overrides,
});
const NOT_CONFIGURED: Raw = { status: "not_configured", base_url: null, label: null, key_present: false, credential_fingerprint: null,
  slot_providers: { text: "near_tee", vision: "near_tee", embedding: "near_tee" }, slots: {}, endpoint: null,
  check_endpoint: "/api/settings/model-fabric/own-server/check" };
const ownReady = (overrides: Raw = {}, slot: Raw = {}): Raw => ({
  status: "ready", reason_code: null, reason_label: null, base_url: URL_HTTP, host: "gpu-host", scheme: "http",
  label: HTTP_LABEL, key_present: true, credential_fingerprint: "0123456789ab",
  slot_providers: { text: "own_server", vision: "near_tee", embedding: "near_tee" }, slots: { text: ownSlot(slot) },
  endpoint: { revision: 2, checked_at: "2026-12-09T10:00:00+00:00", addresses: ["100.101.102.103"],
    models: ["qwen3-32b", "parked-model"], models_dropped: 0, address_changed: false },
  cost_label: "No charge — this is your own server.", check_endpoint: "/api/settings/model-fabric/own-server/check",
  ...overrides,
});
const raw = (own: Raw | null = NOT_CONFIGURED, top: Raw = {}): Raw => ({
  schema_version: "seraph.model-fabric.settings.v1", status: "ready", error_code: null, configuration_status: "ready",
  egress_revision: 8, egress_revoked: false, own_server: own, ...top,
});
const settingsOf = (value: Raw) => normalizeModelFabricSettings(value) as ModelFabricSettingsStatus;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const checkReply = (overrides: Raw = {}, settings: Raw = raw()) => ({ ...settings, own_server_check: {
  outcome: "passed", base_url: URL_HTTP, endpoint_revision: 1, revision_changed: true, models: ["qwen3-32b", "parked-model"],
  saved: false, models_dropped: 0, latency_ms: 37, label: HTTP_LABEL, ...overrides } });

function renderPanel(settings: ModelFabricSettingsStatus | null, extra: Partial<Parameters<typeof OwnServerPanel>[0]> = {}) {
  const props = {
    settings, stale: false,
    onSave: vi.fn(async (_payload: Record<string, unknown>) => settingsOf(raw(ownReady(), { egress_revision: 10 }))),
    onSettings: vi.fn(), onRefresh: vi.fn(async () => {}), ...extra,
  };
  return { ...render(<OwnServerPanel {...props} />), props };
}
const panel = () => screen.getByRole("region", { name: "Where models run" });
const statusLine = () => within(panel()).getAllByRole("status")[0];
const bodyOf = (call: unknown[]) => JSON.parse(String((call[1] as RequestInit).body));

afterEach(() => { vi.unstubAllGlobals(); window.localStorage.clear(); });

async function checkTyped(fetch: ReturnType<typeof vi.fn>, url = URL_HTTP) {
  fireEvent.click(screen.getByRole("radio", { name: "Text: Your own server" }));
  fireEvent.change(screen.getByLabelText("Server address"), { target: { value: url } });
  fireEvent.click(screen.getByRole("button", { name: "Check server" }));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  await screen.findByTestId("own-server-check-result");
}

describe("Where models run", () => {
  it("defaults to NEAR AI for every slot, offers the own server for every slot (PR 4), and contacts nothing", () => {
    const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    expect(statusLine()).toHaveTextContent("Text, screenshots and memory search use NEAR AI.");
    expect(screen.getByRole("radio", { name: "Text: NEAR AI" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Text: Your own server" })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "Text: Your own server" })).toBeEnabled();
    for (const name of ["Screenshots", "Memory search"]) {
      expect(screen.getByRole("radio", { name: `${name}: NEAR AI` })).toBeChecked();
      // PR 3 marked these "coming soon" and disabled them; PR 4 implements both slots.
      expect(screen.getByRole("radio", { name: `${name}: Your own server` })).toBeEnabled();
      expect(screen.getByRole("radio", { name: `${name}: Your own server` })).not.toBeChecked();
    }
    expect(panel()).not.toHaveTextContent("coming soon");
    expect(screen.queryByTestId("own-server-editor")).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("also defaults to NEAR AI on a backend without the own server", () => {
    renderPanel(settingsOf(raw(null)));
    expect(screen.getByRole("radio", { name: "Text: NEAR AI" })).toBeChecked();
  });

  it("choosing your own server saves nothing until Check, a model, your tick and Save", async () => {
    const fetch = vi.fn(async () => json(checkReply())); vi.stubGlobal("fetch", fetch);
    const { props } = renderPanel(settingsOf(raw()));
    fireEvent.click(screen.getByRole("radio", { name: "Text: Your own server" }));
    expect(screen.getByTestId("own-server-editor")).toBeInTheDocument();
    expect(screen.getByTestId("own-server-timeout-note")).toHaveTextContent(OWN_SERVER_TIMEOUT_NOTE);
    expect(screen.getByTestId("own-server-timeout-note")).toHaveTextContent("NEAR chat included");
    const save = screen.getByRole("button", { name: "Save and use for text" });
    expect(save).toBeDisabled();
    expect(screen.getByTestId("own-server-no-label")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: URL_HTTP } });
    fireEvent.change(screen.getByLabelText("Server API key"), { target: { value: "typed-key" } });
    fireEvent.click(screen.getByRole("button", { name: "Check server" }));
    await screen.findByTestId("own-server-check-result");
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/api/settings/model-fabric/own-server/check");
    expect(init.method).toBe("POST");
    expect(bodyOf(fetch.mock.calls[0])).toEqual({ expected_policy_revision: 8, base_url: URL_HTTP, api_key: "typed-key" });
    expect(screen.getByTestId("own-server-check-result")).toHaveTextContent("Your server answered in 37 ms and lists 2 models.");
    expect(screen.getByTestId("own-server-check-result")).toHaveTextContent("This address is not saved yet.");
    expect(props.onSettings).toHaveBeenCalled();
    // Parked models are listed and selectable.
    const picker = screen.getByLabelText("Text model on your server");
    expect(within(picker).getByRole("option", { name: "parked-model" })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: "parked-model" } });
    const tick = screen.getByRole("checkbox", { name: CONSENT });
    expect(tick).not.toBeChecked();
    expect(screen.getByTestId("own-server-consent")).toHaveTextContent(HTTP_LABEL);
    expect(save).toBeDisabled();
    fireEvent.click(tick);
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    expect(vi.mocked(props.onSave).mock.calls[0][0]).toEqual({ expected_policy_revision: 8, own_server: {
      schema_version: "seraph.own_server.setup.v1", base_url: URL_HTTP, slot_providers: { text: "own_server" },
      api_key: "typed-key", slots: { text: { model_id: "parked-model", enabled: true, max_input_tokens: 32768,
        max_output_tokens: 2048, timeout_seconds: 120, data_egress_acknowledged: true } } } });
    // The key never stays in the page.
    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    expect(document.body.innerHTML).not.toContain("typed-key");
    // Check and Save only: no inference request was made.
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("shows the HTTPS label for an https server", async () => {
    const httpsUrl = "https://gpu-host/v1";
    const fetch = vi.fn(async () => json(checkReply({ base_url: httpsUrl, label: HTTPS_LABEL }))); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    await checkTyped(fetch, httpsUrl);
    expect(screen.getByRole("checkbox", { name: `${HTTPS_LABEL}. I allow this for text.` })).not.toBeChecked();
  });

  it("offers no consent when the label does not say what ADR-040 says", async () => {
    const fetch = vi.fn(async () => json(checkReply({ label: "Your own server — text is sent privately to gpu-host" }))); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    await checkTyped(fetch);
    fireEvent.change(screen.getByLabelText("Text model on your server"), { target: { value: "qwen3-32b" } });
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getByTestId("own-server-no-label")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save and use for text" })).toBeDisabled();
  });

  it("an address edited after the check needs a new check", async () => {
    const fetch = vi.fn(async () => json(checkReply())); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    await checkTyped(fetch);
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: "http://other:18081/v1" } });
    expect(screen.queryByTestId("own-server-check-result")).toBeNull();
    expect(screen.getByRole("button", { name: "Save and use for text" })).toBeDisabled();
  });

  it.each([
    [422, { detail: "own_server_url_path_invalid" }, "The address must end in /v1 (or have no path)."],
    [422, { detail: { code: "own_server_address_public", message: "Seraph could not check your own server at gpu-host." } },
      "Your own server at gpu-host is on a public address."],
    [502, { detail: { code: "own_server_unreachable", message: "Your own server at gpu-host did not answer. Check that it is running, or choose NEAR AI for this slot in Settings → Model." } },
      "Your own server at gpu-host did not answer. Check that it is running"],
    [409, { detail: "provider_policy_revision_changed" }, "Model settings changed somewhere else."],
    // A plain sentence is shown as the backend's message, not as a code.
    [403, { detail: "Checking your own server requires a loopback request or an authenticated operator" },
      "Checking your own server requires a loopback request or an authenticated operator"],
    // A 200 without the check result: Seraph could not read the reply; not an outage.
    [200, { schema_version: "seraph.model-fabric.settings.v1", status: "ready" }, "This is not a server outage"],
  ])("a failed check (%s) says why in plain words and stores nothing", async (status, body, text) => {
    const fetch = vi.fn(async () => json(body, status)); vi.stubGlobal("fetch", fetch);
    const { props } = renderPanel(settingsOf(raw()));
    fireEvent.click(screen.getByRole("radio", { name: "Text: Your own server" }));
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: URL_HTTP } });
    fireEvent.click(screen.getByRole("button", { name: "Check server" }));
    expect(await screen.findByTestId("own-server-check-error")).toHaveTextContent(text);
    expect(props.onSettings).not.toHaveBeenCalled();
    expect(props.onSave).not.toHaveBeenCalled();
  });

  it("a check that never got an answer says nothing was changed", async () => {
    const fetch = vi.fn(async () => { throw new TypeError("network"); }); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    fireEvent.click(screen.getByRole("radio", { name: "Text: Your own server" }));
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: URL_HTTP } });
    fireEvent.click(screen.getByRole("button", { name: "Check server" }));
    expect(await screen.findByTestId("own-server-check-error")).toHaveTextContent("Nothing was changed");
  });

  it("rejects limits outside what the backend accepts", async () => {
    const fetch = vi.fn(async () => json(checkReply())); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    await checkTyped(fetch);
    fireEvent.change(screen.getByLabelText("Text model on your server"), { target: { value: "qwen3-32b" } });
    fireEvent.click(screen.getByRole("checkbox", { name: CONSENT }));
    const save = screen.getByRole("button", { name: "Save and use for text" });
    expect(save).toBeEnabled();
    for (const [field, bad, good] of [["Timeout (seconds)", "601", "600"], ["Max input tokens", "0", "8192"],
      ["Max output tokens", "131073", "4096"], ["Temperature (optional, 0–2)", "2.5", "0.7"]]) {
      fireEvent.change(screen.getByLabelText(field), { target: { value: bad } });
      expect(save).toBeDisabled();
      fireEvent.change(screen.getByLabelText(field), { target: { value: good } });
    }
    // The earlier tick was given for other values: it is asked again.
    expect(screen.getByRole("checkbox", { name: CONSENT })).not.toBeChecked();
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: CONSENT }));
    expect(save).toBeEnabled();
  });

  it("collapses advanced limits & optional memory search by default, opens advanced on invalid limits, and shows an unsaved draft hint", () => {
    const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    const memDetails = screen.getByTestId("own-server-memory-optional") as HTMLDetailsElement;
    expect(memDetails.open).toBe(false);
    fireEvent.click(screen.getByRole("radio", { name: "Text: Your own server" }));
    expect(screen.getByTestId("own-server-unsaved-hint")).toHaveTextContent("Not saved yet");
    const advDetails = screen.getByTestId("own-server-advanced") as HTMLDetailsElement;
    expect(advDetails.open).toBe(false);
    fireEvent.change(screen.getByLabelText("Timeout (seconds)"), { target: { value: "601" } });
    expect(advDetails.open).toBe(true);
    fireEvent.change(screen.getByLabelText("Timeout (seconds)"), { target: { value: "600" } });
    expect(advDetails.open).toBe(true);
  });
});

const OWN_ROUTE = { inference_ready: true, reasons: [], policy: "own_server_only", reason_label: null };

describe("Saved own server", () => {
  // The row's tone dot (kit ToneDot since #1368 slice 5): good is green, warn amber, bad red.
  const dotOf = () => panel().querySelector("[aria-hidden='true']")?.getAttribute("data-tone") ?? "";

  it("stale settings are only a last-known statement, never green", () => {
    renderPanel(settingsOf(raw(ownReady())), { stale: true, route: OWN_ROUTE });
    expect(statusLine()).toHaveTextContent("Last known: text is set to your own server at gpu-host.");
    expect(dotOf()).not.toBe("good");
  });

  it.each([
    ["own_server_route_inactive", "Your own server is not the active chat route yet — see Settings → Model."],
    ["own_server_deadline_insufficient", "There was not enough time left to ask your own server at gpu-host. Try again, or raise the timeout in Settings → Model."],
  ])("a blocked chat route (%s) is shown with its reason, never green", (code, label) => {
    renderPanel(settingsOf(raw(ownReady())), { route: { inference_ready: false, reasons: [code], policy: "own_server_only",
      reason_label: label } });
    expect(statusLine()).toHaveTextContent("Text is set to your own server at gpu-host.");
    expect(statusLine()).not.toHaveTextContent("runs");
    expect(screen.getByTestId("own-server-reason")).toHaveTextContent(label);
    expect(dotOf()).not.toBe("good");
  });

  it.each(["own_server_purpose_consent_required", "provider_policy_revoked"])(
    "a route waiting on the operator's OK (%s) is amber, not red", (code) => {
      renderPanel(settingsOf(raw(ownReady())), { route: { inference_ready: false, reasons: [code], policy: "own_server_only",
        reason_label: "Seraph needs your OK before sending text to your own server." } });
      expect(screen.getByTestId("own-server-reason")).toHaveTextContent("Seraph needs your OK before sending text to your own server.");
      expect(dotOf()).toBe("warn");
    });

  it("a blocked route that is not about consent is red", () => {
    renderPanel(settingsOf(raw(ownReady())), { route: { inference_ready: false, reasons: ["own_server_route_inactive"],
      policy: "own_server_only", reason_label: null } });
    expect(dotOf()).toBe("bad");
  });

  it("without the chat route it says it can't confirm it, and is not green", () => {
    renderPanel(settingsOf(raw(ownReady())), { route: null });
    expect(statusLine()).toHaveTextContent("Text is set to your own server at gpu-host.");
    expect(panel()).toHaveTextContent("Seraph can't confirm the chat route right now.");
    expect(dotOf()).not.toBe("good");
  });

  it("a ready chat route is green", () => {
    renderPanel(settingsOf(raw(ownReady())), { route: OWN_ROUTE });
    expect(dotOf()).toBe("good");
  });

  it("reports text set to the own server, the key only as a fingerprint, and the honest label", () => {
    const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw(ownReady(), { active_inference_provider: "own_server" })), { route: OWN_ROUTE });
    expect(statusLine()).toHaveTextContent("Text is set to your own server at gpu-host.");
    expect(panel()).toHaveTextContent("No charge — this is your own server.");
    expect(screen.getByRole("radio", { name: "Text: Your own server" })).toBeChecked();
    expect(screen.getByTestId("own-server-key-line")).toHaveTextContent("API key saved (fingerprint 0123456789ab).");
    expect(screen.queryByLabelText("Server API key")).toBeNull();
    expect(screen.getByTestId("own-server-saved-check")).toHaveTextContent("2 models listed");
    // Consent carries over unchanged; no tick is asked and none is sent.
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("asks for the OK again when the model changes", () => {
    renderPanel(settingsOf(raw(ownReady())));
    fireEvent.change(screen.getByLabelText("Text model on your server"), { target: { value: "parked-model" } });
    expect(screen.getByRole("checkbox", { name: CONSENT })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("Test sends one request only on click and shows whether and how fast the server answered", async () => {
    const fetch = vi.fn(async () => json({ profile_id: "own_server.text", capability: "text", outcome: "passed", error_code: null,
      own_server_test: { latency_ms: 812, response_model: "/models/qwen3-32b", cost_label: "No charge — this is your own server.",
        message: "Your server answered in 812 ms." } })); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw(ownReady({}, { timeout_seconds: 600 }))));
    expect(screen.getByTestId("own-server-test")).toHaveTextContent("The first call to a model that isn't loaded yet can be slow; Test waits up to 180 seconds.");
    expect(fetch).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(await screen.findByTestId("own-server-test-result")).toHaveTextContent("Your server answered in 812 ms. It reported the model /models/qwen3-32b.");
    expect(fetch).toHaveBeenCalledTimes(1);
    const [url] = fetch.mock.calls[0] as unknown as [string];
    expect(url).toContain("/api/settings/model-fabric/canary");
    expect(bodyOf(fetch.mock.calls[0])).toEqual({ profile_id: "own_server.text", capability: "text", timeout_seconds: 180 });
  });

  it("a failed Test says so plainly", async () => {
    const fetch = vi.fn(async () => json({ profile_id: "own_server.text", capability: "text", outcome: "failed", error_code: "own_server_timeout",
      own_server_test: { latency_ms: null, response_model: null, message: null } })); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw(ownReady())));
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(await screen.findByTestId("own-server-test-result")).toHaveTextContent("Your own server at gpu-host did not answer in time.");
  });

  it.each([
    "own_server_slot_unconfigured", "own_server_slot_disabled", "own_server_base_url_required", "own_server_not_checked",
    "own_server_address_changed", "own_server_model_not_listed", "own_server_purpose_consent_required",
    "own_server_credential_unavailable",
  ])("a blocked slot (%s) shows a plain reason that points at Settings → Model, and no Test", code => {
    renderPanel(settingsOf(raw(ownReady({ status: "blocked", reason_code: code }, { status: "blocked", reason_code: code, consent_current: false }))));
    expect(statusLine()).toHaveTextContent("Text is set to your own server, but it is blocked.");
    expect(screen.getByTestId("own-server-reason")).toHaveTextContent("Settings → Model");
    expect(screen.getByTestId("own-server-reason").textContent).not.toContain(code);
    expect(screen.queryByTestId("own-server-test")).toBeNull();
  });

  it("prefers the backend's reason label", () => {
    renderPanel(settingsOf(raw(ownReady({ status: "blocked" }, { status: "blocked", reason_code: "own_server_not_checked",
      reason_label: "Check your own server at gpu-host in Settings → Model before using it." }))));
    expect(screen.getByTestId("own-server-reason")).toHaveTextContent("Check your own server at gpu-host in Settings → Model before using it.");
  });

  it("an address that moved since the check blocks Save until the server is checked again", () => {
    const own = ownReady({ status: "blocked" }, { status: "blocked", reason_code: "own_server_address_changed", consent_current: false });
    (own.endpoint as Raw).address_changed = true;
    renderPanel(settingsOf(raw(own)));
    expect(screen.getByTestId("own-server-address-moved")).toHaveTextContent("changed since you checked it. Check the server again in Settings → Model.");
    fireEvent.click(screen.getByRole("checkbox", { name: CONSENT }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it.each([
    ["Max input tokens", "16384"], ["Max output tokens", "4096"], ["Timeout (seconds)", "300"], ["Temperature (optional, 0–2)", "0.4"],
  ])("changing %s withdraws consent on the backend, so the OK is asked again", (field, value) => {
    renderPanel(settingsOf(raw(ownReady())));
    fireEvent.change(screen.getByLabelText(field), { target: { value } });
    const tick = screen.getByRole("checkbox", { name: CONSENT });
    expect(tick).not.toBeChecked();
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    expect(screen.getByTestId("own-server-save-blocker")).toHaveTextContent("Tick the box above to allow it.");
    fireEvent.click(tick);
    expect(save).toBeEnabled();
  });

  it("a tick never survives a changed input: the box is unticked in the same render", () => {
    renderPanel(settingsOf(raw(ownReady())));
    fireEvent.change(screen.getByLabelText("Timeout (seconds)"), { target: { value: "300" } });
    fireEvent.click(screen.getByRole("checkbox", { name: CONSENT }));
    expect(screen.getByRole("checkbox", { name: CONSENT })).toBeChecked();
    fireEvent.change(screen.getByLabelText("Timeout (seconds)"), { target: { value: "301" } });
    expect(screen.getByRole("checkbox", { name: CONSENT })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("a refused save says why, sent the tick, and leaves no typed key in the page", async () => {
    const onSave = vi.fn(async (_payload: Record<string, unknown>): Promise<ModelFabricSettingsStatus> => {
      throw new Error("Request failed: 409 · own_server_not_checked");
    });
    renderPanel(settingsOf(raw(ownReady())), { onSave });
    fireEvent.change(screen.getByLabelText("Timeout (seconds)"), { target: { value: "300" } });
    fireEvent.click(screen.getByRole("button", { name: "Replace key" }));
    fireEvent.change(screen.getByLabelText("Server API key"), { target: { value: "typed-secret-key" } });
    fireEvent.click(screen.getByRole("checkbox", { name: CONSENT }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByTestId("own-server-failure")).toHaveTextContent("Check your own server at gpu-host in Settings → Model before using it.");
    const sent = onSave.mock.calls[0][0] as { own_server: { api_key: string; slots: { text: Record<string, unknown> } } };
    expect(sent.own_server.slots.text).toMatchObject({ timeout_seconds: 300, data_egress_acknowledged: true });
    expect(sent.own_server.api_key).toBe("typed-secret-key");
    await waitFor(() => expect(document.body.innerHTML).not.toContain("typed-secret-key"));
    expect((screen.getByLabelText("Server API key") as HTMLInputElement).value).toBe("");
  });

  it("a revoked egress policy is never green and says so in plain words", () => {
    renderPanel(settingsOf(raw(ownReady(), { egress_revoked: true })));
    expect(statusLine()).toHaveTextContent("Text is set to your own server, but it is blocked.");
    expect(screen.getByTestId("own-server-reason")).toHaveTextContent("switched off (revoked). Allow it again for this slot in Settings → Model.");
    expect(screen.getByTestId("own-server-reason").textContent).not.toContain("provider_policy_revoked");
  });

  it("says why Save is off", async () => {
    const fetch = vi.fn(async () => json(checkReply())); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    fireEvent.click(screen.getByRole("radio", { name: "Text: Your own server" }));
    const blocker = () => screen.getByTestId("own-server-save-blocker");
    expect(blocker()).toHaveTextContent("Enter the server address.");
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: URL_HTTP } });
    expect(blocker()).toHaveTextContent("Check this address before you save it.");
    fireEvent.click(screen.getByRole("button", { name: "Check server" }));
    await screen.findByTestId("own-server-check-result");
    expect(blocker()).toHaveTextContent("Choose a model.");
  });

  it("switching text back to NEAR AI is one explicit save", async () => {
    const { props } = renderPanel(settingsOf(raw(ownReady())));
    fireEvent.click(screen.getByRole("radio", { name: "Text: NEAR AI" }));
    expect(props.onSave).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Use NEAR AI for text" }));
    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    expect(vi.mocked(props.onSave).mock.calls[0][0]).toEqual({ expected_policy_revision: 8, own_server: {
      schema_version: "seraph.own_server.setup.v1", slot_providers: { text: "near_tee" } } });
  });

  it("removes the key, or replaces it write-only", async () => {
    const { props } = renderPanel(settingsOf(raw(ownReady())));
    fireEvent.click(screen.getByRole("button", { name: "Replace key" }));
    fireEvent.change(screen.getByLabelText("Server API key"), { target: { value: "new-key" } });
    // A new key withdraws consent: the OK is asked again.
    expect(screen.getByRole("checkbox", { name: CONSENT })).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Keep the saved key" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove key" }));
    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    expect(vi.mocked(props.onSave).mock.calls[0][0]).toEqual({ expected_policy_revision: 8, own_server: {
      schema_version: "seraph.own_server.setup.v1", clear_api_key: true } });
  });

  it("warns that a saved key is dropped when the address moves to another host", async () => {
    const fetch = vi.fn(async () => json(checkReply({ base_url: "http://other-host:18081/v1", label: "Your own server — text is sent unencrypted to other-host" })));
    vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw(ownReady())));
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: "http://other-host:18081/v1" } });
    fireEvent.click(screen.getByRole("button", { name: "Check server" }));
    await screen.findByTestId("own-server-check-result");
    // The saved key is not sent with a check of another address.
    expect(bodyOf(fetch.mock.calls[0])).toEqual({ expected_policy_revision: 8, base_url: "http://other-host:18081/v1" });
    expect(screen.getByTestId("own-server-key-dropped")).toBeInTheDocument();
  });

  it("nothing can be saved or checked from last-known settings or an unreadable block", () => {
    const stale = renderPanel(settingsOf(raw(ownReady())), { stale: true });
    expect(screen.getByRole("button", { name: "Check server" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByTestId("own-server-stale")).toHaveTextContent("Showing last-known settings; changes wait");
    stale.unmount();
    renderPanel(settingsOf(raw(ownReady(), { configuration_status: "degraded" })));
    expect(statusLine()).toHaveTextContent("Seraph can't read where its models run.");
    expect(screen.queryByRole("button", { name: "Check server" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Test" })).toBeNull();
  });

  it("treats a missing configuration on a fresh workspace as configurable, not unreadable", () => {
    renderPanel(settingsOf(raw(NOT_CONFIGURED, { configuration_status: "missing", egress_revision: 1 })));
    expect(statusLine()).toHaveTextContent("Text, screenshots and memory search use NEAR AI.");
    expect(panel()).not.toHaveTextContent("Seraph can't read where its models run.");
    expect(screen.getByRole("radio", { name: "Text: NEAR AI" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Text: Your own server" })).toBeEnabled();
    expect(screen.getByRole("radio", { name: "Screenshots: Your own server" })).toBeEnabled();
    expect(screen.getByRole("radio", { name: "Memory search: Your own server" })).toBeEnabled();
  });

  it("an unreadable own-server block is reported, not guessed", () => {
    renderPanel(settingsOf(raw({ ...ownReady(), slot_providers: { text: "somewhere" } })));
    expect(statusLine()).toHaveTextContent("Seraph can't read where its models run.");
    expect(screen.queryByRole("radio")).toBeNull();
  });
});

// ---- ADR-040 PR 4: screenshots and memory search on the operator's own server.

const SHOT_LABEL = "Your own server — screenshots are sent unencrypted to gpu-host";
const MEMORY_LABEL = "Your own server — memory text is sent unencrypted to gpu-host";
const SHOT_CONSENT = `${SHOT_LABEL}. I allow this for screenshots.`;
const MEMORY_CONSENT = `${MEMORY_LABEL}. I allow this for memory search.`;
const REINDEX_CONSENT = `${MEMORY_LABEL}. I allow re-indexing my memories there.`;
const DESTINATION_ID = "own_server:2:abcdef";
const ALL_MODELS = ["qwen3-32b", "parked-model", "qwen3-vl", "bge-m3"];

const visionSlot = (overrides: Raw = {}): Raw => ownSlot({ model_id: "qwen3-vl", max_input_tokens: 16384, profile_id: "own_server.vision",
  label: SHOT_LABEL, max_batch_size: null, test: null, test_required: false, structured_output: { mode: "prompt_json", checked_at: null }, ...overrides });
const embeddingSlot = (overrides: Raw = {}): Raw => ownSlot({ model_id: "bge-m3", max_input_tokens: 8192, max_output_tokens: 1,
  profile_id: "own_server.embedding", label: MEMORY_LABEL, max_batch_size: 16, temperature: null,
  test: { dimension: 1024, checked_at: "2026-12-09T12:00:00+00:00", response_model: "bge-m3" }, test_required: false,
  structured_output: null, ...overrides });
const reindex = (overrides: Raw = {}, job: Raw | null = null): Raw => ({
  schema_version: "seraph.memory.embedding_reindex.v1", slot_configured: true, slot_reason_code: null,
  namespace: "own_server:r2:bge-m3:1024:v1", provider: "own_server", model: "bge-m3", measured_dimension: 1024,
  index_complete: false, recall_mode: "lexical", index_reason_code: null, notice: null, max_items: 5000, automatic: false, job,
  destination: { provider: "own_server", host: "gpu-host", endpoint_revision: 2, id: DESTINATION_ID, label: MEMORY_LABEL },
  ...overrides,
});
const runningJob: Raw = { job_id: "job-1", status: "running", reason_code: null, live: true, planned_items: 120, indexed_items: 40,
  skipped_existing: 3, oversize_items: 0, batches: 3, spent_microusd: 0 };
/** Text on NEAR AI; screenshots and/or memory search on the own server. */
const ownSlots = ({ vision = visionSlot(), embedding = embeddingSlot(), index = reindex(), top = {} }:
  { vision?: Raw | null; embedding?: Raw | null; index?: Raw | null; top?: Raw } = {}): Raw => {
  const slots: Raw = {};
  if (vision) slots.vision = vision;
  if (embedding) slots.embedding = embedding;
  const own = ownReady({
    slot_providers: { text: "near_tee", vision: vision ? "own_server" : "near_tee", embedding: embedding ? "own_server" : "near_tee" },
    slots, embedding_index: embedding ? index : null,
  });
  (own.endpoint as Raw).models = ALL_MODELS;
  return raw(own, top);
};

describe("Screenshots and memory search on your own server (PR 4)", () => {
  it("saves the screenshot slot on its own, with its own label and tick", async () => {
    const fetch = vi.fn(async () => json(checkReply({ models: ALL_MODELS }))); vi.stubGlobal("fetch", fetch);
    const { props } = renderPanel(settingsOf(raw()));
    fireEvent.click(screen.getByRole("radio", { name: "Screenshots: Your own server" }));
    expect(screen.getByTestId("own-server-editor")).toBeInTheDocument();
    expect(screen.getByTestId("own-server-vision-no-label")).toHaveTextContent("where your screenshots goes");
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: URL_HTTP } });
    fireEvent.click(screen.getByRole("button", { name: "Check server" }));
    await screen.findByTestId("own-server-check-result");
    fireEvent.change(screen.getByLabelText("Screenshot model on your server"), { target: { value: "qwen3-vl" } });
    const tick = screen.getByRole("checkbox", { name: SHOT_CONSENT });
    expect(tick).not.toBeChecked();
    expect(screen.getByTestId("own-server-vision-consent")).toHaveTextContent(SHOT_LABEL);
    expect(screen.getByTestId("own-server-vision-consent").textContent).not.toMatch(/private|local-only|confidential|TEE|verified/i);
    const save = screen.getByRole("button", { name: "Save and use for screenshots" });
    expect(save).toBeDisabled();
    fireEvent.click(tick);
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    expect(vi.mocked(props.onSave).mock.calls[0][0]).toEqual({ expected_policy_revision: 8, own_server: {
      schema_version: "seraph.own_server.setup.v1", base_url: URL_HTTP, slot_providers: { vision: "own_server" },
      slots: { vision: { model_id: "qwen3-vl", enabled: true, max_input_tokens: 16384, max_output_tokens: 2048,
        timeout_seconds: 120, data_egress_acknowledged: true } } } });
    // Check and Save only: no inference request was made.
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("saves the memory search slot with a batch size, one output token and no temperature", async () => {
    const fetch = vi.fn(async () => json(checkReply({ models: ALL_MODELS }))); vi.stubGlobal("fetch", fetch);
    const { props } = renderPanel(settingsOf(raw()));
    fireEvent.click(screen.getByRole("radio", { name: "Memory search: Your own server" }));
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: URL_HTTP } });
    fireEvent.click(screen.getByRole("button", { name: "Check server" }));
    await screen.findByTestId("own-server-check-result");
    fireEvent.change(screen.getByLabelText("Memory search model on your server"), { target: { value: "bge-m3" } });
    expect(screen.queryByLabelText("Memory search: temperature (optional, 0–2)")).toBeNull();
    expect(screen.queryByLabelText("Memory search: max output tokens")).toBeNull();
    expect(screen.getByTestId("own-server-embedding-timeout-note")).toHaveTextContent(OWN_SERVER_TIMEOUT_NOTE);
    const batch = screen.getByLabelText("Memory search: inputs per request (1–64)");
    expect(batch).toHaveValue("16");
    const save = screen.getByRole("button", { name: "Save and use for memory search" });
    fireEvent.change(batch, { target: { value: "65" } });
    fireEvent.click(screen.getByRole("checkbox", { name: MEMORY_CONSENT }));
    expect(save).toBeDisabled();
    fireEvent.change(batch, { target: { value: "32" } });
    // The tick was given for another batch size: it is asked again.
    expect(screen.getByRole("checkbox", { name: MEMORY_CONSENT })).not.toBeChecked();
    fireEvent.click(screen.getByRole("checkbox", { name: MEMORY_CONSENT }));
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    expect(vi.mocked(props.onSave).mock.calls[0][0]).toEqual({ expected_policy_revision: 8, own_server: {
      schema_version: "seraph.own_server.setup.v1", base_url: URL_HTTP, slot_providers: { embedding: "own_server" },
      slots: { embedding: { model_id: "bge-m3", enabled: true, max_input_tokens: 8192, max_output_tokens: 1,
        timeout_seconds: 120, temperature: null, max_batch_size: 32, data_egress_acknowledged: true } } } });
  });

  it("says which slots run on the own server while text stays on NEAR AI", () => {
    renderPanel(settingsOf(ownSlots()));
    expect(statusLine()).toHaveTextContent("Text uses NEAR AI. Screenshots and memory search are set to your own server at gpu-host.");
    expect(screen.getByRole("radio", { name: "Screenshots: Your own server" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Memory search: Your own server" })).toBeChecked();
    expect(screen.getByTestId("own-server-vision-status")).toHaveTextContent("No charge — this is your own server.");
    // Saved and consented: no slot tick is asked.
    expect(screen.queryByRole("checkbox", { name: SHOT_CONSENT })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: MEMORY_CONSENT })).toBeNull();
    for (const text of [statusLine().textContent, screen.getByTestId("own-server-vision-status").textContent,
      screen.getByTestId("own-server-embedding-status").textContent, screen.getByTestId("own-server-reindex-consent").textContent]) {
      expect(text).not.toMatch(/private|local-only|confidential|\bTEE\b|verified/i);
    }
  });

  it.each([
    ["Memory search: max input tokens", "4096"], ["Memory search: timeout (seconds)", "30"], ["Memory search: inputs per request (1–64)", "8"],
  ])("changing %s asks for the memory search OK again, bound to the new value", (field, value) => {
    renderPanel(settingsOf(ownSlots()));
    const save = screen.getByRole("button", { name: "Save memory search" });
    expect(save).toBeEnabled();
    fireEvent.change(screen.getByLabelText(field), { target: { value } });
    const tick = screen.getByRole("checkbox", { name: MEMORY_CONSENT });
    expect(tick).not.toBeChecked();
    expect(save).toBeDisabled();
    fireEvent.click(tick);
    expect(save).toBeEnabled();
    // The screenshot slot's consent is its own and is untouched.
    expect(screen.queryByRole("checkbox", { name: SHOT_CONSENT })).toBeNull();
  });

  it("offers the memory search Test when the only reason is that it needs one, and shows the vector size", async () => {
    const fetch = vi.fn(async () => json({ profile_id: "own_server.embedding", capability: "embedding", outcome: "passed", error_code: null,
      own_server_test: { latency_ms: 25, response_model: null, message: "Your server answered in 25 ms.", dimension: 1024 } }));
    vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(ownSlots({ vision: null, embedding: embeddingSlot({ status: "blocked", test: null, test_required: true,
      reason_code: "own_server_embedding_test_required", reason_label: null }) })));
    expect(screen.getByTestId("own-server-embedding-status")).toHaveTextContent(
      "Run Test for memory search on your own server at gpu-host in Settings → Model, so Seraph knows the size of its vectors.");
    expect(screen.getByTestId("own-server-embedding-saved-test")).toHaveTextContent("needs one passing Test");
    expect(fetch).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Test memory search" }));
    expect(await screen.findByTestId("own-server-embedding-test-result")).toHaveTextContent("Your server answered in 25 ms. Its vectors have 1024 numbers.");
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(String((fetch.mock.calls[0] as unknown as [string])[0])).toContain("/api/settings/model-fabric/canary");
    expect(bodyOf(fetch.mock.calls[0])).toEqual({ profile_id: "own_server.embedding", capability: "embedding", timeout_seconds: 120 });
  });

  it("offers no memory search Test for any other block", () => {
    renderPanel(settingsOf(ownSlots({ vision: null, embedding: embeddingSlot({ status: "blocked", reason_code: "own_server_model_not_listed" }) })));
    expect(screen.queryByRole("button", { name: "Test memory search" })).toBeNull();
    expect(screen.getByTestId("own-server-embedding-status")).toHaveTextContent("no longer lists the model");
  });

  it("tests screenshots with the fixed image request", async () => {
    const fetch = vi.fn(async () => json({ outcome: "passed", error_code: null, own_server_test: { latency_ms: 300, message: null } }));
    vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(ownSlots({ embedding: null })));
    expect(screen.getByTestId("own-server-vision-test")).toHaveTextContent("a tiny fixed image (none of your screenshots)");
    fireEvent.click(screen.getByRole("button", { name: "Test screenshots" }));
    expect(await screen.findByTestId("own-server-vision-test-result")).toHaveTextContent("Your server answered in 300 ms.");
    expect(bodyOf(fetch.mock.calls[0])).toEqual({ profile_id: "own_server.vision", capability: "vision", timeout_seconds: 120 });
  });

  it.each([
    ["json_schema", "passed", null, "Your server followed the JSON schema."],
    ["prompt_json", "failed", "own_server_structured_output_invalid",
      "Your server did not follow the JSON schema. Screenshot analysis keeps asking for JSON in the prompt and checks every answer strictly."],
  ])("Check structured output (%s) says in plain words what screenshot analysis now asks for", async (mode, outcome, code, text) => {
    const fetch = vi.fn(async () => json({ outcome, error_code: code,
      own_server_test: { latency_ms: 500, structured_mode: mode } }));
    vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(ownSlots({ embedding: null })));
    expect(screen.getByTestId("own-server-vision-structured")).toHaveTextContent("Seraph asks for JSON in the prompt and checks every answer strictly.");
    expect(fetch).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Check structured output" }));
    expect(await screen.findByTestId("own-server-vision-structured-result")).toHaveTextContent(text);
    expect(bodyOf(fetch.mock.calls[0])).toEqual({ profile_id: "own_server.vision", capability: "structured_output", timeout_seconds: 120 });
  });

  it.each([
    ["json_schema", "Screenshots keep using the JSON schema."],
    ["prompt_json", "Screenshots keep asking for JSON in the prompt and checking every answer strictly."],
  ])("a structured-output check that never reached the server leaves %s as it was", async (mode, keeps) => {
    vi.stubGlobal("fetch", vi.fn(async () => json({ outcome: "failed", error_code: "own_server_unreachable",
      own_server_test: { latency_ms: null, structured_mode: mode } })));
    renderPanel(settingsOf(ownSlots({ embedding: null, vision: visionSlot({ structured_output: { mode,
      checked_at: mode === "json_schema" ? "2026-12-09T11:00:00+00:00" : null } }) })));
    fireEvent.click(screen.getByRole("button", { name: "Check structured output" }));
    const result = await screen.findByTestId("own-server-vision-structured-result");
    expect(result).toHaveTextContent("Your own server at gpu-host did not answer.");
    expect(result).toHaveTextContent(keeps);
    expect(result.textContent).not.toMatch(/followed the JSON schema|did not follow/);
    expect(result).not.toHaveClass("text-green-400");
  });

  it("shows the schema mode once a structured-output check passed for the exact profile", () => {
    renderPanel(settingsOf(ownSlots({ embedding: null, vision: visionSlot({ structured_output: { mode: "json_schema", checked_at: "2026-12-09T11:00:00+00:00" } }) })));
    expect(screen.getByTestId("own-server-vision-structured")).toHaveTextContent("in a JSON schema your server followed (checked 2026-12-09T11:00:00+00:00)");
  });

  it("switching memory search back to NEAR AI is one explicit save", async () => {
    const { props } = renderPanel(settingsOf(ownSlots()));
    fireEvent.click(screen.getByRole("radio", { name: "Memory search: NEAR AI" }));
    expect(props.onSave).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Use NEAR AI for memory search" }));
    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    expect(vi.mocked(props.onSave).mock.calls[0][0]).toEqual({ expected_policy_revision: 8, own_server: {
      schema_version: "seraph.own_server.setup.v1", slot_providers: { embedding: "near_tee" } } });
  });
});

describe("Memory re-index on your own server (PR 4)", () => {
  const start = () => screen.getByRole("button", { name: "Start re-index" });

  it("starts only on click, with a tick naming the destination that is never pre-ticked", async () => {
    const fetch = vi.fn(async () => json({ job_id: "job-1" }, 202)); vi.stubGlobal("fetch", fetch);
    const { props } = renderPanel(settingsOf(ownSlots({ vision: null })));
    expect(screen.getByTestId("own-server-recall")).toHaveTextContent("memory search matches words, not meaning");
    const tick = screen.getByRole("checkbox", { name: REINDEX_CONSENT });
    expect(tick).not.toBeChecked();
    expect(screen.getByTestId("own-server-reindex-consent")).toHaveTextContent("gpu-host");
    expect(start()).toBeDisabled();
    expect(fetch).not.toHaveBeenCalled();
    fireEvent.click(tick);
    // The tick is bound to the run size too.
    fireEvent.change(screen.getByLabelText("Memories to index this run"), { target: { value: "500" } });
    expect(screen.getByRole("checkbox", { name: REINDEX_CONSENT })).not.toBeChecked();
    expect(start()).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: REINDEX_CONSENT }));
    expect(start()).toBeEnabled();
    fireEvent.click(start());
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    const [url] = fetch.mock.calls[0] as unknown as [string];
    expect(url).toContain("/api/settings/model-fabric/near-tee/embedding-reindex");
    expect(bodyOf(fetch.mock.calls[0])).toMatchObject({ expected_policy_revision: 8, max_items: 500,
      memory_egress_acknowledged: true, memory_egress_destination: DESTINATION_ID });
    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    expect(await screen.findByTestId("own-server-reindex-message")).toHaveTextContent("Re-index started at background priority");
    // No tick outlives the start.
    expect(screen.getByRole("checkbox", { name: REINDEX_CONSENT })).not.toBeChecked();
  });

  it("a refused start says why in plain words", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json({ detail: "own_server_memory_egress_destination_changed" }, 409)));
    renderPanel(settingsOf(ownSlots({ vision: null })));
    fireEvent.click(screen.getByRole("checkbox", { name: REINDEX_CONSENT }));
    fireEvent.click(start());
    expect(await screen.findByTestId("own-server-failure")).toHaveTextContent("Where memory text would go changed");
  });

  it("shows progress while a run is live, and cancels it", async () => {
    const fetch = vi.fn(async () => json({})); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(ownSlots({ vision: null, index: reindex({}, runningJob) })));
    expect(screen.getByRole("status", { name: "Re-index progress" })).toHaveTextContent("Re-index running: 40 of 120 memories indexed in 3 batches, 3 already current.");
    expect(screen.queryByRole("button", { name: "Start re-index" })).toBeNull();
    expect(screen.getByTestId("own-server-recall")).toHaveTextContent("not meaning");
    fireEvent.click(screen.getByRole("button", { name: "Cancel re-index" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    expect(String((fetch.mock.calls[0] as unknown as [string])[0])).toContain("/embedding-reindex/cancel");
    expect(bodyOf(fetch.mock.calls[0])).toEqual({ job_id: "job-1" });
  });

  it("a cancelled run resumes when started again", () => {
    renderPanel(settingsOf(ownSlots({ vision: null, index: reindex({}, { ...runningJob, status: "cancelled", live: false }) })));
    expect(screen.getByRole("button", { name: "Resume re-index" })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: REINDEX_CONSENT }));
    expect(screen.getByRole("button", { name: "Resume re-index" })).toBeEnabled();
  });

  it("recall is by meaning only once the index is complete", () => {
    renderPanel(settingsOf(ownSlots({ vision: null, index: reindex({ recall_mode: "semantic", index_complete: true },
      { ...runningJob, status: "succeeded", live: false, indexed_items: 120 }) })));
    expect(screen.getByTestId("own-server-recall")).toHaveTextContent("Recall: by meaning, using vectors from your own server (1024 numbers each).");
  });

  it("offers no consent and no start when the destination does not read as honest", () => {
    renderPanel(settingsOf(ownSlots({ vision: null, index: reindex({ destination: { provider: "own_server", host: "gpu-host",
      endpoint_revision: 2, id: DESTINATION_ID, label: "Your own server — memory text is sent privately to gpu-host" } }) })));
    expect(screen.queryByRole("checkbox", { name: /re-indexing my memories/ })).toBeNull();
    expect(start()).toBeDisabled();
    expect(screen.getByTestId("own-server-reindex-blocker")).toHaveTextContent("Seraph can't say where memory text would go");
  });

  it.each([
    ["running", { ...runningJob }],
    ["blocked", { ...runningJob, status: "blocked", live: false, reason_code: "own_server_unreachable" }],
    ["cancelled", { ...runningJob, status: "cancelled", live: false, reason_code: "operator_cancelled" }],
    ["succeeded", { ...runningJob, status: "succeeded", live: false, reason_code: null }],
    ["failed", { ...runningJob, status: "blocked", live: false, reason_code: "own_server_reindex_failed" }],
    ["interrupted", { ...runningJob, status: "cancelled", live: false, reason_code: "own_server_reindex_interrupted" }],
    // A code the panel has no wording for is never shown raw.
    ["unworded", { ...runningJob, status: "blocked", live: false, reason_code: "near_tee_reindex_failed" }],
  ] as const)("never names NEAR for a re-index into the own server (%s)", (_state, job) => {
    renderPanel(settingsOf(ownSlots({ vision: null, index: reindex({ index_reason_code: "own_server_reindex_items_remaining",
      notice: "Semantic recall is unavailable: memory recall uses lexical search until the re-index of your memories on your own server completes." },
    job) })));
    const text = screen.getByTestId("own-server-reindex").textContent ?? "";
    expect(text).not.toMatch(/NEAR|near[ _-]?tee/i);
    expect(text).toMatch(/your own server|gpu-host/);
  });

  it("a refused start or cancel never names NEAR", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json({ detail: "own_server_reindex_already_running" }, 409)));
    renderPanel(settingsOf(ownSlots({ vision: null })));
    fireEvent.click(screen.getByRole("checkbox", { name: REINDEX_CONSENT }));
    fireEvent.click(start());
    const failure = await screen.findByTestId("own-server-failure");
    expect(failure).toHaveTextContent("A re-index into your own server at gpu-host is already running.");
    expect(failure.textContent).not.toMatch(/NEAR|near[ _-]?tee/i);
  });

  it("cannot start before memory search has passed its Test", () => {
    renderPanel(settingsOf(ownSlots({ vision: null, embedding: embeddingSlot({ status: "blocked", test: null, test_required: true,
      reason_code: "own_server_embedding_test_required" }) })));
    fireEvent.click(screen.getByRole("checkbox", { name: REINDEX_CONSENT }));
    expect(start()).toBeDisabled();
    expect(screen.getByTestId("own-server-reindex-blocker")).toHaveTextContent("Run Test for memory search first");
  });
});
