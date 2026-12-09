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
  it("defaults to NEAR AI for every slot, offers the own server only for text, and contacts nothing", () => {
    const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
    renderPanel(settingsOf(raw()));
    expect(statusLine()).toHaveTextContent("Text, screenshots and memory search use NEAR AI.");
    expect(screen.getByRole("radio", { name: "Text: NEAR AI" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Text: Your own server" })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "Text: Your own server" })).toBeEnabled();
    for (const name of ["Screenshots", "Memory search"]) {
      expect(screen.getByRole("radio", { name: `${name}: NEAR AI` })).toBeChecked();
      expect(screen.getByRole("radio", { name: `${name}: Your own server` })).toBeDisabled();
    }
    expect(panel()).toHaveTextContent("Your own server (coming soon)");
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
});

const OWN_ROUTE = { inference_ready: true, reasons: [], policy: "own_server_only", reason_label: null };

describe("Saved own server", () => {
  const dotOf = () => panel().querySelector("[aria-hidden='true']")?.className ?? "";

  it("stale settings are only a last-known statement, never green", () => {
    renderPanel(settingsOf(raw(ownReady())), { stale: true, route: OWN_ROUTE });
    expect(statusLine()).toHaveTextContent("Last known: text is set to your own server at gpu-host.");
    expect(dotOf()).not.toContain("green");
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
    expect(dotOf()).not.toContain("green");
  });

  it.each(["own_server_purpose_consent_required", "provider_policy_revoked"])(
    "a route waiting on the operator's OK (%s) is amber, not red", (code) => {
      renderPanel(settingsOf(raw(ownReady())), { route: { inference_ready: false, reasons: [code], policy: "own_server_only",
        reason_label: "Seraph needs your OK before sending text to your own server." } });
      expect(screen.getByTestId("own-server-reason")).toHaveTextContent("Seraph needs your OK before sending text to your own server.");
      expect(dotOf()).toContain("yellow");
    });

  it("a blocked route that is not about consent is red", () => {
    renderPanel(settingsOf(raw(ownReady())), { route: { inference_ready: false, reasons: ["own_server_route_inactive"],
      policy: "own_server_only", reason_label: null } });
    expect(dotOf()).toContain("red");
  });

  it("without the chat route it says it can't confirm it, and is not green", () => {
    renderPanel(settingsOf(raw(ownReady())), { route: null });
    expect(statusLine()).toHaveTextContent("Text is set to your own server at gpu-host.");
    expect(panel()).toHaveTextContent("Seraph can't confirm the chat route right now.");
    expect(dotOf()).not.toContain("green");
  });

  it("a ready chat route is green", () => {
    renderPanel(settingsOf(raw(ownReady())), { route: OWN_ROUTE });
    expect(dotOf()).toContain("green");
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

  it("an unreadable own-server block is reported, not guessed", () => {
    renderPanel(settingsOf(raw({ ...ownReady(), slot_providers: { text: "somewhere" } })));
    expect(statusLine()).toHaveTextContent("Seraph can't read where its models run.");
    expect(screen.queryByRole("radio")).toBeNull();
  });
});
