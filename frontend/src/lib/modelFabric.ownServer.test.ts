import { describe, expect, it } from "vitest";
import {
  OWN_SERVER_IMPLEMENTED_SLOTS, OWN_SERVER_WORDED_CODES, honestOwnServerLabel, ownServerSlotLabelFrom, normalizeModelFabricSettings, normalizeOwnServerCheck,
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
    expect(honestOwnServerLabel("Your own server — screenshots are sent unencrypted to gpu-host", "http://gpu-host/v1", "text")).toBeNull();
    expect(honestOwnServerLabel("Your own server — text are sent unencrypted to gpu-host", "http://gpu-host/v1", "text")).toBeNull();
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

// ADR-040 PR 4: the vision and embedding slots, the embedding Test and the own-server re-index.

const SHOT_LABEL = "Your own server — screenshots are sent unencrypted to gpu-host";
const MEMORY_LABEL = "Your own server — memory text is sent unencrypted to gpu-host";
const visionSlot = (overrides: Raw = {}): Raw => slot({ model_id: "qwen3-vl", profile_id: "own_server.vision", label: SHOT_LABEL,
  max_batch_size: null, test: null, test_required: false,
  structured_output: { mode: "json_schema", checked_at: "2026-12-09T11:00:00+00:00" }, ...overrides });
const embeddingSlot = (overrides: Raw = {}): Raw => slot({ model_id: "bge-m3", profile_id: "own_server.embedding", label: MEMORY_LABEL,
  max_output_tokens: 1, max_input_tokens: 8192, max_batch_size: 32, temperature: null,
  test: { dimension: 1024, checked_at: "2026-12-09T12:00:00+00:00", response_model: "bge-m3" }, test_required: false,
  structured_output: null, ...overrides });
const ownIndex = (overrides: Raw = {}, destination: Raw = {}): Raw => ({
  schema_version: "seraph.memory.embedding_reindex.v1", slot_configured: true, slot_reason_code: null,
  namespace: "own_server:r2:bge-m3:1024:v1", provider: "own_server", model: "bge-m3", measured_dimension: 1024,
  index_complete: false, recall_mode: "lexical", index_reason_code: null, notice: "Memory search matches words until the re-index completes.",
  max_items: 5000, automatic: false,
  job: { job_id: "job-1", status: "running", reason_code: null, live: true, planned_items: 120, indexed_items: 40,
    skipped_existing: 3, oversize_items: 1, batches: 3, spent_microusd: 0, request_uuid: "should-be-dropped" },
  destination: { provider: "own_server", host: "gpu-host", endpoint_revision: 2, id: "own_server:2:abcdef", label: MEMORY_LABEL, ...destination },
  ...overrides,
});
const allSlots = (overrides: Raw = {}): Raw => setup({
  slot_providers: { text: "own_server", vision: "own_server", embedding: "own_server" },
  slots: { text: slot(), vision: visionSlot(), embedding: embeddingSlot() }, embedding_index: ownIndex(), ...overrides,
});

describe("own server vision and embedding slots (PR 4)", () => {
  it("every slot can move to the operator's own server", () => {
    expect([...OWN_SERVER_IMPLEMENTED_SLOTS]).toEqual(["text", "vision", "embedding"]);
  });

  it("reads the per-slot fields and drops anything it does not know", () => {
    const value = normalizeOwnServerSetup(allSlots({ slots: { text: slot(), vision: visionSlot({ api_key: "secret-value" }),
      embedding: embeddingSlot({ extra: "secret-value" }) } }));
    expect(value?.slots.vision).toMatchObject({ label: SHOT_LABEL, max_batch_size: null, test: null, test_required: false,
      structured_output: { mode: "json_schema", checked_at: "2026-12-09T11:00:00+00:00" }, profile_id: "own_server.vision" });
    expect(value?.slots.embedding).toMatchObject({ label: MEMORY_LABEL, max_batch_size: 32, temperature: null, test_required: false,
      test: { dimension: 1024, checked_at: "2026-12-09T12:00:00+00:00", response_model: "bge-m3" }, structured_output: null });
    expect(value?.slots.text).toMatchObject({ max_batch_size: null, test: null, test_required: false, structured_output: null });
    expect(JSON.stringify(value)).not.toContain("secret-value");
  });

  it("never claims json_schema for vision unless the backend says so", () => {
    for (const structured of [null, { mode: "json-schema" }, { mode: "anything" }]) {
      const value = normalizeOwnServerSetup(allSlots({ slots: { vision: visionSlot({ structured_output: structured }) } }));
      expect(value?.slots.vision?.structured_output?.mode).toBe("prompt_json");
    }
  });

  it("an embedding slot without a readable Test answer needs a Test", () => {
    const value = normalizeOwnServerSetup(allSlots({ slots: { embedding: embeddingSlot({ test: null, test_required: undefined,
      status: "blocked", reason_code: "own_server_embedding_test_required" }) } }));
    expect(value?.slots.embedding?.test_required).toBe(true);
    expect(value?.slots.embedding?.test).toBeNull();
  });

  it("drops a slot label that names the wrong data, wording or host", () => {
    for (const label of [
      "Your own server — text is sent unencrypted to gpu-host",
      "Your own server — memory text is sent privately to gpu-host",
      "Your own server — memory text is sent unencrypted to other-host",
      "Your own server — memory text is sent over HTTPS to gpu-host",
    ]) {
      const value = normalizeOwnServerSetup(allSlots({ slots: { embedding: embeddingSlot({ label }) } }));
      expect(value?.slots.embedding?.label).toBeNull();
    }
    const vision = normalizeOwnServerSetup(allSlots({ slots: { vision: visionSlot({ label: MEMORY_LABEL }) } }));
    expect(vision?.slots.vision?.label).toBeNull();
  });

  it("reads the own-server re-index status with its destination", () => {
    const index = normalizeOwnServerSetup(allSlots())?.embedding_index;
    expect(index).toMatchObject({ provider: "own_server", recall_mode: "lexical", index_complete: false, max_items: 5000,
      measured_dimension: 1024, destination: { provider: "own_server", host: "gpu-host", endpoint_revision: 2,
        id: "own_server:2:abcdef", label: MEMORY_LABEL } });
    expect(index?.job).toMatchObject({ job_id: "job-1", status: "running", live: true, planned_items: 120, indexed_items: 40,
      skipped_existing: 3, oversize_items: 1, batches: 3 });
    expect(JSON.stringify(index)).not.toContain("should-be-dropped");
    expect(index).not.toHaveProperty("automatic");
    // Semantic only when the index is complete.
    expect(normalizeOwnServerSetup(allSlots({ embedding_index: ownIndex({ recall_mode: "semantic", index_complete: false }) }))
      ?.embedding_index?.recall_mode).toBe("lexical");
    expect(normalizeOwnServerSetup(allSlots({ embedding_index: ownIndex({ recall_mode: "semantic", index_complete: true }) }))
      ?.embedding_index?.recall_mode).toBe("semantic");
  });

  it.each([
    ["a label with other wording", { label: "Your own server — memory text is sent privately to gpu-host" }],
    ["a label for another slot", { label: HTTP_LABEL }],
    ["a host that is not the saved address", { host: "other-host" }],
    ["a label naming another host", { label: "Your own server — memory text is sent unencrypted to other-host" }],
    ["another provider", { provider: "near_tee" }],
    ["no id", { id: "" }],
    ["an id with spaces", { id: "own server 2" }],
    ["no endpoint revision", { endpoint_revision: 0 }],
  ])("keeps no re-index destination for %s", (_name, destination) => {
    const index = normalizeOwnServerSetup(allSlots({ embedding_index: ownIndex({}, destination) }))?.embedding_index;
    expect(index?.provider).toBe("own_server");
    expect(index?.destination).toBeNull();
  });

  it("reads no own-server re-index status that names another provider", () => {
    expect(normalizeOwnServerSetup(allSlots({ embedding_index: ownIndex({ provider: "near_tee", destination: null }) }))?.embedding_index).toBeNull();
    expect(normalizeOwnServerSetup(allSlots({ embedding_index: null }))?.embedding_index).toBeNull();
  });

  it("derives a slot's label from the text label of the same address, re-checked", () => {
    expect(ownServerSlotLabelFrom(HTTP_LABEL, "http://gpu-host:18081/v1", "vision")).toBe(SHOT_LABEL);
    expect(ownServerSlotLabelFrom(HTTP_LABEL, "http://gpu-host:18081/v1", "embedding")).toBe(MEMORY_LABEL);
    expect(ownServerSlotLabelFrom(HTTPS_LABEL, "https://gpu-host/v1", "embedding")).toBe("Your own server — memory text is sent over HTTPS to gpu-host");
    expect(ownServerSlotLabelFrom(HTTP_LABEL, "http://other-host/v1", "vision")).toBeNull();
    expect(ownServerSlotLabelFrom("Your own server — text is sent privately to gpu-host", "http://gpu-host/v1", "vision")).toBeNull();
    expect(ownServerSlotLabelFrom(null, "http://gpu-host/v1", "vision")).toBeNull();
  });

  it("reads the embedding Test's vector size and the structured-output mode", () => {
    expect(normalizeOwnServerTest({ outcome: "passed", error_code: null, own_server_test: { latency_ms: 40, response_model: "bge-m3",
      message: null, dimension: 1024 } })).toMatchObject({ dimension: 1024, latency_ms: 40 });
    expect(normalizeOwnServerTest({ outcome: "passed", error_code: null, own_server_test: { dimension: -3 } })?.dimension).toBeNull();
    expect(normalizeOwnServerTest({ outcome: "passed", error_code: null, own_server_test: { structured_mode: "json_schema" } })?.structured_mode).toBe("json_schema");
    expect(normalizeOwnServerTest({ outcome: "failed", error_code: null, own_server_test: { structured_mode: "prompt_json" } })?.structured_mode).toBe("prompt_json");
    expect(normalizeOwnServerTest({ outcome: "passed", error_code: null, own_server_test: { structured_mode: "trust-me" } })?.structured_mode).toBeNull();
  });

  it("words the embedding and re-index codes plainly", () => {
    expect(ownServerCodeText("own_server_embedding_test_required", "gpu-host"))
      .toBe("Run Test for memory search on your own server at gpu-host in Settings → Model, so Seraph knows the size of its vectors.");
    expect(ownServerCodeText("own_server_embedding_dimension_mismatch", "gpu-host"))
      .toBe("Your own server at gpu-host returned vectors of another size than the last Test. Run Test again in Settings → Model, then re-index memory.");
    for (const code of ["own_server_memory_egress_destination_required", "own_server_memory_egress_destination_changed"]) {
      expect(OWN_SERVER_WORDED_CODES).toContain(code);
      expect(ownServerCodeText(code, "gpu-host")).toContain("Settings → Model");
    }
  });

  it("builds a per-slot PUT body: embedding sends a batch size, one output token and no temperature", () => {
    const fields = { model_id: "bge-m3", enabled: true, max_input_tokens: 8192, max_output_tokens: 99, timeout_seconds: 60,
      temperature: 0.5, max_batch_size: 32 };
    expect(ownServerSavePayload({ revision: 9, providers: { embedding: "own_server" }, slots: { embedding: fields }, acknowledged: true }))
      .toEqual({ expected_policy_revision: 9, own_server: { schema_version: "seraph.own_server.setup.v1",
        slot_providers: { embedding: "own_server" }, slots: { embedding: { model_id: "bge-m3", enabled: true, max_input_tokens: 8192,
          max_output_tokens: 1, timeout_seconds: 60, temperature: null, max_batch_size: 32, data_egress_acknowledged: true } } } });
    const vision = ownServerSavePayload({ revision: 9, providers: { vision: "own_server" },
      slots: { vision: { model_id: "qwen3-vl", enabled: true, max_input_tokens: 16384, max_output_tokens: 2048, timeout_seconds: 120 } } });
    expect(vision).toEqual({ expected_policy_revision: 9, own_server: { schema_version: "seraph.own_server.setup.v1",
      slot_providers: { vision: "own_server" }, slots: { vision: { model_id: "qwen3-vl", enabled: true, max_input_tokens: 16384,
        max_output_tokens: 2048, timeout_seconds: 120, data_egress_acknowledged: false } } } });
  });
});
