import { describe, expect, it } from "vitest";
import {
  OWN_SERVER_WORDED_CODES, honestOwnServerLabel, normalizeModelFabricSettings, normalizeOwnServerCheck,
  normalizeOwnServerSetup, normalizeOwnServerTest, ownServerCodeText, ownServerErrorCode, ownServerSavePayload,
} from "./modelFabric";

// ADR-040 (#1452 PR 3): the frontend mirror of the own-server settings API.
// Synthetic payloads only; no server is contacted.

const HTTP_LABEL = "Your own server — text is sent unencrypted to gpu-host";
const HTTPS_LABEL = "Your own server — text is sent over HTTPS to gpu-host";

type Raw = Record<string, unknown>;
const slot = (overrides: Raw = {}): Raw => ({
  model_id: "qwen3-32b", max_input_tokens: 32768, max_output_tokens: 2048, enabled: true, timeout_seconds: 120,
  temperature: null, provider: "own_server", profile_id: "own_server.text", status: "ready", reason_code: null,
  reason_label: null, consent_current: true, label: HTTP_LABEL, ...overrides,
});
const setup = (overrides: Raw = {}): Raw => ({
  status: "ready", reason_code: null, reason_label: null, base_url: "http://gpu-host:18081/v1", host: "gpu-host",
  scheme: "http", label: HTTP_LABEL, key_present: true, credential_fingerprint: "0123456789ab",
  slot_providers: { text: "own_server", vision: "near_tee", embedding: "near_tee" }, slots: { text: slot() },
  endpoint: { revision: 2, checked_at: "2026-12-09T10:00:00+00:00", addresses: ["100.101.102.103"],
    models: ["qwen3-32b", "parked-model"], models_dropped: 1, address_changed: false },
  cost_label: "No charge — this is your own server.", check_endpoint: "/api/settings/model-fabric/own-server/check",
  ...overrides,
});

describe("own server settings mirror", () => {
  it("reads the backend status and drops anything it does not know, a stray key included", () => {
    const value = normalizeOwnServerSetup(setup({ api_key: "secret-value", slots: { text: slot({ api_key: "secret-value" }) } }));
    expect(value?.status).toBe("ready");
    expect(value?.slots.text?.model_id).toBe("qwen3-32b");
    expect(value?.endpoint?.models).toEqual(["qwen3-32b", "parked-model"]);
    expect(JSON.stringify(value)).not.toContain("secret-value");
  });

  it("reads the not-configured shape: every slot on NEAR AI", () => {
    const value = normalizeOwnServerSetup({ status: "not_configured", base_url: null, label: null, key_present: false,
      credential_fingerprint: null, slot_providers: { text: "near_tee", vision: "near_tee", embedding: "near_tee" },
      slots: {}, endpoint: null, check_endpoint: "/x" });
    expect(value?.slot_providers).toEqual({ text: "near_tee", vision: "near_tee", embedding: "near_tee" });
    expect(value?.label).toBeNull();
  });

  it("marks an unreadable own-server block instead of guessing", () => {
    const base = { schema_version: "seraph.model-fabric.settings.v1", status: "ready" };
    expect(normalizeModelFabricSettings({ ...base, own_server: setup({ slot_providers: { text: "openrouter" } }) })?.own_server_metadata_unavailable).toBe(true);
    expect(normalizeModelFabricSettings({ ...base, own_server: setup({ slots: { text: slot({ timeout_seconds: 601 }) } }) })?.own_server_metadata_unavailable).toBe(true);
    expect(normalizeModelFabricSettings(base)?.own_server_metadata_unavailable).toBe(false);
  });

  it("keeps the honest label only when it matches ADR-040 and the scheme", () => {
    expect(honestOwnServerLabel(HTTP_LABEL, "http://gpu-host:18081/v1")).toBe(HTTP_LABEL);
    expect(honestOwnServerLabel(HTTPS_LABEL, "https://gpu-host/v1")).toBe(HTTPS_LABEL);
    // Scheme mismatch either way.
    expect(honestOwnServerLabel(HTTPS_LABEL, "http://gpu-host:18081/v1")).toBeNull();
    expect(honestOwnServerLabel(HTTP_LABEL, "https://gpu-host/v1")).toBeNull();
    // Any other wording is never shown as the consent label.
    for (const word of ["private", "local-only", "confidential", "TEE", "verified"]) {
      expect(honestOwnServerLabel(`Your own server — text is sent ${word} to gpu-host`, "http://gpu-host/v1")).toBeNull();
      expect(honestOwnServerLabel(`${HTTP_LABEL} (${word})`, "http://gpu-host/v1")).toBeNull();
    }
    expect(honestOwnServerLabel("Your own server — screenshots is sent unencrypted to gpu-host", "http://gpu-host/v1", "text")).toBeNull();
    // The host must be the base URL's host.
    expect(honestOwnServerLabel(HTTP_LABEL, "http://other-host:18081/v1")).toBeNull();
    expect(honestOwnServerLabel("Your own server — text is sent unencrypted to GPU-Host", "http://gpu-host/v1")).not.toBeNull();
    expect(honestOwnServerLabel("Your own server — text is sent unencrypted to fd00::5", "http://[fd00::5]:18081/v1")).not.toBeNull();
    expect(honestOwnServerLabel("Your own server — text is sent unencrypted to fd00::6", "http://[fd00::5]:18081/v1")).toBeNull();
  });

  it("reads the check result and bounds model ids as the backend does", () => {
    const check = normalizeOwnServerCheck({ outcome: "passed", base_url: "http://gpu-host:18081/v1", endpoint_revision: 3,
      revision_changed: true, models: ["a", "a", "has space", "x".repeat(257), "b"], saved: false, models_dropped: 0,
      latency_ms: 42, label: HTTP_LABEL });
    expect(check?.models).toEqual(["a", "b"]);
    expect(check?.saved).toBe(false);
    expect(normalizeOwnServerCheck({ outcome: "failed" })).toBeNull();
  });

  it("reads the Test reply", () => {
    expect(normalizeOwnServerTest({ outcome: "passed", error_code: null, own_server_test: { latency_ms: 812,
      response_model: "/models/qwen3-32b", cost_label: "No charge — this is your own server.", message: "Your server answered in 812 ms." } }))
      .toEqual({ outcome: "passed", error_code: null, latency_ms: 812, response_model: "/models/qwen3-32b",
        cost_label: "No charge — this is your own server.", message: "Your server answered in 812 ms." });
  });

  it("words every block and failure code plainly, names the host and points at Settings → Model", () => {
    for (const code of [
      "own_server_slot_unconfigured", "own_server_slot_disabled", "own_server_slot_not_implemented",
      "own_server_base_url_required", "own_server_not_checked", "own_server_address_changed",
      "own_server_model_not_listed", "own_server_purpose_consent_required", "own_server_unreachable",
      "own_server_timeout", "own_server_deadline_insufficient", "own_server_http_error", "own_server_redirect_refused",
      "own_server_input_too_large", "own_server_credential_unavailable", "own_server_acknowledgement_required",
    ]) {
      expect(OWN_SERVER_WORDED_CODES).toContain(code);
      const text = ownServerCodeText(code, "gpu-host");
      expect(text).toContain("Settings → Model");
      expect(text).not.toMatch(/private|local-only|confidential|TEE|verified/i);
    }
    expect(ownServerCodeText("own_server_address_changed", "gpu-host"))
      .toBe("The address of your own server at gpu-host changed since you checked it. Check the server again in Settings → Model.");
    expect(ownServerCodeText("own_server_unreachable", "gpu-host")).toMatch(/^Your own server at gpu-host did not answer/);
    expect(ownServerCodeText("own_server_something_new", null)).toBe("Your own server could not answer this request. Check the server in Settings → Model.");
    expect(ownServerCodeText("provider_policy_revoked", "h")).toBe("Sending data to model providers is switched off (revoked). Allow it again for this slot in Settings → Model.");
    expect(ownServerCodeText("configuration_unreadable", "h")).toContain("Settings → Model");
    expect(ownServerCodeText("own_server_check_unreadable", "h")).toContain("not a server outage");
    for (const code of OWN_SERVER_WORDED_CODES) expect(ownServerCodeText(code, "h")).not.toMatch(/\{server\}|\{Server\}/);
  });

  it("finds the code in a save error", () => {
    expect(ownServerErrorCode("Request failed: 409 · own_server_address_changed")).toBe("own_server_address_changed");
    expect(ownServerErrorCode("Request failed: 409 · provider_policy_revision_changed")).toBe("provider_policy_revision_changed");
    expect(ownServerErrorCode("Request failed: 500")).toBeNull();
  });

  it("builds the PUT body: the acknowledgement is true only for an enabled slot and an explicit tick", () => {
    const text = { model_id: "m", enabled: true, max_input_tokens: 10, max_output_tokens: 5, timeout_seconds: 600 };
    expect(ownServerSavePayload({ revision: 7, base_url: "http://h/v1", providers: { text: "own_server" }, text, acknowledged: true, api_key: "k" }))
      .toEqual({ expected_policy_revision: 7, own_server: { schema_version: "seraph.own_server.setup.v1", base_url: "http://h/v1",
        slot_providers: { text: "own_server" }, api_key: "k",
        slots: { text: { model_id: "m", enabled: true, max_input_tokens: 10, max_output_tokens: 5, timeout_seconds: 600,
          data_egress_acknowledged: true } } } });
    const unticked = ownServerSavePayload({ revision: 7, text }) as { own_server: { slots: { text: Raw } } };
    expect(unticked.own_server.slots.text.data_egress_acknowledged).toBe(false);
    const off = ownServerSavePayload({ revision: 7, text: { ...text, enabled: false, temperature: 0.2 }, acknowledged: true }) as { own_server: { slots: { text: Raw } } };
    expect(off.own_server.slots.text).toMatchObject({ data_egress_acknowledged: false, temperature: 0.2 });
    expect(ownServerSavePayload({ revision: 7, providers: { text: "near_tee" } }))
      .toEqual({ expected_policy_revision: 7, own_server: { schema_version: "seraph.own_server.setup.v1", slot_providers: { text: "near_tee" } } });
    expect(ownServerSavePayload({ revision: 7, clear_api_key: true, api_key: "  " }))
      .toEqual({ expected_policy_revision: 7, own_server: { schema_version: "seraph.own_server.setup.v1", clear_api_key: true } });
  });
});
