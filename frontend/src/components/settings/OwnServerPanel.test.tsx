import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  formatTokenLimit,
  normalizeModelFabricSettings,
  OWN_SERVER_LIMITS,
  parseTokenLimit,
} from "../../lib/modelFabric";
import type { ModelFabricSettingsStatus } from "../../lib/modelFabric";
import { OwnServerPanel } from "./OwnServerPanel";

const URL_HTTP = "http://127.0.0.1:18081/v1";
const HTTP_LABEL = "Your own server — text is sent unencrypted to 127.0.0.1";

type Raw = Record<string, unknown>;
const ownSlot = (overrides: Raw = {}): Raw => ({
  model_id: "qwen4-35b-a3b",
  max_input_tokens: 524288,
  max_output_tokens: 65536,
  enabled: true,
  timeout_seconds: 120,
  temperature: null,
  provider: "own_server",
  profile_id: "own_server.text",
  status: "ready",
  reason_code: null,
  reason_label: null,
  consent_current: true,
  label: HTTP_LABEL,
  reasoning_effort: "high",
  ...overrides,
});

const NOT_CONFIGURED: Raw = {
  status: "not_configured",
  base_url: null,
  label: null,
  key_present: false,
  credential_fingerprint: null,
  slot_providers: { text: "near_tee", vision: "near_tee", embedding: "near_tee" },
  slots: {},
  endpoint: null,
  check_endpoint: "/api/settings/model-fabric/own-server/check",
};

const ownReady = (overrides: Raw = {}): Raw => ({
  status: "ready",
  reason_code: null,
  reason_label: null,
  base_url: URL_HTTP,
  host: "127.0.0.1",
  scheme: "http",
  label: HTTP_LABEL,
  key_present: false,
  credential_fingerprint: null,
  slot_providers: { text: "own_server", vision: "own_server", embedding: "near_tee" },
  slots: {
    text: ownSlot(),
    vision: ownSlot({
      profile_id: "own_server.vision",
      reasoning_effort: "none",
      structured_output: { mode: "json_schema", checked_at: "2026-12-17T09:00:00+00:00" },
    }),
  },
  endpoint: {
    revision: 1,
    checked_at: "2026-12-17T09:00:00+00:00",
    addresses: ["127.0.0.1"],
    models: ["inkling-2-mini", "qwen4-35b-a3b"],
    models_dropped: 0,
    address_changed: false,
  },
  cost_label: "No charge — this is your own server.",
  check_endpoint: "/api/settings/model-fabric/own-server/check",
  ...overrides,
});

const raw = (own: Raw | null = NOT_CONFIGURED, top: Raw = {}): Raw => ({
  schema_version: "seraph.model-fabric.settings.v1",
  status: "ready",
  error_code: null,
  configuration_status: "ready",
  egress_revision: 7,
  egress_revoked: false,
  own_server: own,
  ...top,
});

const settingsOf = (value: Raw) => normalizeModelFabricSettings(value) as ModelFabricSettingsStatus;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

const checkReply = (models: string[] = ["inkling-2-mini", "qwen4-35b-a3b"], base_url = URL_HTTP) => ({
  ...raw({
    ...NOT_CONFIGURED,
    endpoint: null,
  }),
  own_server_check: {
    outcome: "passed",
    base_url,
    endpoint_revision: 1,
    revision_changed: true,
    models,
    saved: false,
    models_dropped: 0,
    latency_ms: 22,
    label: HTTP_LABEL,
  },
});

function renderPanel(
  settings: ModelFabricSettingsStatus | null,
  extra: Partial<Parameters<typeof OwnServerPanel>[0]> = {},
) {
  const onSave = vi.fn(async (_payload: Record<string, unknown>) =>
    settingsOf(raw(ownReady(), { egress_revision: 9 })),
  );
  const onSettings = vi.fn();
  const onRefresh = vi.fn(async () => {});
  const onScreenPatch = vi.fn(async () => true);
  const props = {
    settings,
    stale: false,
    onSave,
    onSettings,
    onRefresh,
    screen: { analysis_enabled: false, provider: "" },
    onScreenPatch,
    ...extra,
  };
  return { ...render(<OwnServerPanel {...props} />), props: { ...props, onSave, onScreenPatch } };
}

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe("token shorthand helpers", () => {
  it("parses and formats binary token limits accurately", () => {
    expect(parseTokenLimit("512K", OWN_SERVER_LIMITS.maxInputTokens)).toBe(524288);
    expect(parseTokenLimit("64k", OWN_SERVER_LIMITS.maxOutputTokens)).toBe(65536);
    expect(parseTokenLimit("1M", OWN_SERVER_LIMITS.maxInputTokens)).toBe(1048576);
    expect(parseTokenLimit("8192", OWN_SERVER_LIMITS.maxInputTokens)).toBe(8192);
    expect(parseTokenLimit("0", OWN_SERVER_LIMITS.maxInputTokens)).toBeNull();
    expect(parseTokenLimit("999M", OWN_SERVER_LIMITS.maxInputTokens)).toBeNull();
    expect(parseTokenLimit("abc", OWN_SERVER_LIMITS.maxInputTokens)).toBeNull();

    expect(formatTokenLimit(524288)).toBe("512K");
    expect(formatTokenLimit(65536)).toBe("64K");
    expect(formatTokenLimit(1048576)).toBe("1M");
    expect(formatTokenLimit(12000)).toBe("12000");
  });
});

describe("OwnServerPanel single-Apply UX", () => {
  it("fetches models, configures a model once, and applies all slots plus screenshot toggle", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/own-server/check")) {
        return json(checkReply(["inkling-2-mini", "qwen4-35b-a3b"]));
      }
      if (url.includes("/model-fabric/canary")) {
        return json({
          outcome: "passed",
          own_server_test: { latency_ms: 41, response_model: "qwen4-35b-a3b", structured_mode: "json_schema" },
        });
      }
      return json({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const { props } = renderPanel(settingsOf(raw()));
    expect(screen.getByRole("radio", { name: "NEAR AI" })).toBeChecked();

    fireEvent.click(screen.getByRole("radio", { name: "Your own server" }));
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: URL_HTTP } });
    fireEvent.click(screen.getByRole("button", { name: "Fetch available models" }));

    expect(await screen.findByText(/Found 2 models/)).toBeInTheDocument();
    const qwenCard = screen.getByTestId("own-server-model-card-qwen4-35b-a3b");
    fireEvent.click(within(qwenCard).getByRole("button"));

    fireEvent.change(screen.getByLabelText("qwen4-35b-a3b: Context window"), { target: { value: "512K" } });
    fireEvent.change(screen.getByLabelText("qwen4-35b-a3b: Max output tokens"), { target: { value: "64K" } });
    fireEvent.click(screen.getByLabelText("qwen4-35b-a3b: Text"));
    fireEvent.click(screen.getByLabelText("qwen4-35b-a3b: Image"));
    fireEvent.change(screen.getByLabelText("qwen4-35b-a3b: Chat reasoning"), { target: { value: "high" } });
    fireEvent.change(screen.getByLabelText("qwen4-35b-a3b: Screenshot reasoning"), { target: { value: "none" } });

    fireEvent.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    const savedPayload = props.onSave.mock.calls[0][0] as {
      own_server: {
        base_url: string;
        slot_providers: Record<string, string>;
        slots: Record<string, Record<string, unknown>>;
      };
    };
    expect(savedPayload.own_server.base_url).toBe(URL_HTTP);
    expect(savedPayload.own_server.slot_providers).toEqual({
      text: "own_server",
      vision: "own_server",
      embedding: "near_tee",
    });
    expect(savedPayload.own_server.slots.text).toMatchObject({
      model_id: "qwen4-35b-a3b",
      enabled: true,
      max_input_tokens: 524288,
      max_output_tokens: 65536,
      reasoning_effort: "high",
      data_egress_acknowledged: true,
    });
    expect(savedPayload.own_server.slots.vision).toMatchObject({
      model_id: "qwen4-35b-a3b",
      enabled: true,
      max_input_tokens: 524288,
      max_output_tokens: 65536,
      reasoning_effort: "none",
      data_egress_acknowledged: true,
    });
    expect(props.onScreenPatch).toHaveBeenCalledWith({ enabled: true, provider: "own_server" });
    expect(await screen.findByTestId("own-server-notice")).toHaveTextContent("Settings applied.");
  });

  it("moves capability ownership between models, validates token bounds, and supports Cancel", async () => {
    const { props } = renderPanel(settingsOf(raw(ownReady())));
    expect(screen.getByLabelText("qwen4-35b-a3b: Text")).toBeChecked();
    expect(screen.getByLabelText("qwen4-35b-a3b: Context window")).toHaveValue("512K");
    expect(screen.getByLabelText("qwen4-35b-a3b: Max output tokens")).toHaveValue("64K");

    // Assign Text to inkling-2-mini -> automatically unassigns Text from qwen4-35b-a3b.
    const inklingCard = screen.getByTestId("own-server-model-card-inkling-2-mini");
    fireEvent.click(within(inklingCard).getByRole("button"));
    fireEvent.click(screen.getByLabelText("inkling-2-mini: Text"));
    expect(screen.getByLabelText("inkling-2-mini: Text")).toBeChecked();

    fireEvent.change(screen.getByLabelText("inkling-2-mini: Context window"), { target: { value: "bad" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(await screen.findByTestId("own-server-failure")).toHaveTextContent("Invalid Context window");
    expect(props.onSave).not.toHaveBeenCalled();

    // Cancel restores saved ownership and limits cleanly.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByTestId("own-server-failure")).toBeNull();
    expect(screen.getByLabelText("qwen4-35b-a3b: Text")).toBeChecked();
  });

  it("switches all slots back to NEAR AI and disables own-server screenshot analysis on Apply", async () => {
    const { props } = renderPanel(settingsOf(raw(ownReady())), {
      screen: { analysis_enabled: true, provider: "own_server" },
    });
    fireEvent.click(screen.getByRole("radio", { name: "NEAR AI" }));
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    const savedPayload = props.onSave.mock.calls[0][0] as {
      own_server: { slot_providers: Record<string, string> };
    };
    expect(savedPayload.own_server.slot_providers).toEqual({
      text: "near_tee",
      vision: "near_tee",
      embedding: "near_tee",
    });
    expect(props.onScreenPatch).toHaveBeenCalledWith({ enabled: false });
  });

  it("auto-fills context window and max output tokens from Hangar /v1/models metadata", async () => {
    const hangarMetadata = {
      "qwen4-35b-a3b": {
        context_length: 524288,
        max_completion_tokens: 32768,
        capabilities: ["tools", "vision", "reasoning"],
        status: "up",
        default_parameters: { temperature: 1.0, top_p: 0.95, presence_penalty: 0.0 },
        mode_parameters: {
          non_thinking: { temperature: 0.7, top_p: 0.8, presence_penalty: 1.5 },
        },
      },
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/own-server/check")) {
        return json({
          ...checkReply(["qwen4-35b-a3b"]),
          own_server_check: {
            outcome: "passed",
            base_url: URL_HTTP,
            endpoint_revision: 1,
            revision_changed: true,
            models: ["qwen4-35b-a3b"],
            saved: false,
            models_dropped: 0,
            latency_ms: 19,
            label: HTTP_LABEL,
            model_metadata: hangarMetadata,
          },
        });
      }
      return json({
        outcome: "passed",
        own_server_test: { latency_ms: 30, response_model: "qwen4-35b-a3b", structured_mode: "json_schema" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    const { props } = renderPanel(settingsOf(raw()));
    fireEvent.click(screen.getByRole("radio", { name: "Your own server" }));
    fireEvent.change(screen.getByLabelText("Server address"), { target: { value: URL_HTTP } });
    fireEvent.click(screen.getByRole("button", { name: "Fetch available models" }));

    expect(await screen.findByText(/Found 1 model/)).toBeInTheDocument();
    expect(screen.getByLabelText("qwen4-35b-a3b: Context window")).toHaveValue("512K");
    expect(screen.getByLabelText("qwen4-35b-a3b: Max output tokens")).toHaveValue("32K");
    expect(screen.getByText(/Server capabilities: tools, vision, reasoning/)).toBeInTheDocument();

    fireEvent.click(screen.getByLabelText("qwen4-35b-a3b: Text"));
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(props.onSave).toHaveBeenCalledTimes(1));
    const savedPayload = props.onSave.mock.calls[0][0] as {
      own_server: { slots: { text: Record<string, unknown> } };
    };
    expect(savedPayload.own_server.slots.text.max_input_tokens).toBe(524288);
    expect(savedPayload.own_server.slots.text.max_output_tokens).toBe(32768);
  });

  it("keeps NEAR AI radio selected when base_url stays stored and preserves fetched drafts across settings sync", async () => {
    const nearWithStoredUrl = settingsOf(
      raw({
        ...ownReady(),
        status: "configured",
        slot_providers: { text: "near_tee", vision: "near_tee", embedding: "near_tee" },
      }),
    );
    const { rerender, props } = renderPanel(nearWithStoredUrl);
    expect(screen.getByRole("radio", { name: "NEAR AI" })).toBeChecked();

    // When fetchModels runs on an already-configured own_server panel, props refresh must not wipe fetched drafts.
    const hangarMetadata = {
      "qwen4-35b-a3b": {
        context_length: 524288,
        max_completion_tokens: 32768,
        capabilities: ["tools", "vision", "reasoning"],
        status: "up",
      },
      "inkling-2-mini": {
        context_length: 393216,
        max_completion_tokens: 32768,
        capabilities: ["tools", "vision", "reasoning"],
        status: "parked",
      },
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/own-server/check")) {
        return json({
          ...raw({ ...ownReady(), endpoint: null }),
          own_server_check: {
            outcome: "passed",
            base_url: "http://127.0.0.1:18082/v1",
            endpoint_revision: 3,
            revision_changed: true,
            models: ["qwen4-35b-a3b", "inkling-2-mini"],
            saved: false,
            models_dropped: 0,
            latency_ms: 15,
            label: HTTP_LABEL,
            model_metadata: hangarMetadata,
          },
        });
      }
      return json({
        outcome: "passed",
        own_server_test: { latency_ms: 20, response_model: "qwen4-35b-a3b", structured_mode: "json_schema" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    rerender(
      <OwnServerPanel
        {...props}
        settings={settingsOf(raw(ownReady()))}
        onSettings={(next) => {
          props.onSettings(next);
          rerender(
            <OwnServerPanel
              {...props}
              settings={next}
              screen={{ analysis_enabled: false, provider: "" }}
            />,
          );
        }}
      />,
    );
    fireEvent.change(screen.getByLabelText("Server address"), {
      target: { value: "http://127.0.0.1:18082/v1" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Fetch available models" }));
    expect(await screen.findByText(/Found 2 models/)).toBeInTheDocument();
    expect(screen.getByText(/Server capabilities: tools, vision, reasoning/)).toBeInTheDocument();

    // Non-embedding model capabilities disable checking Memory search while still allowing unchecking.
    expect(screen.getByLabelText("qwen4-35b-a3b: Memory search")).toBeDisabled();
    expect(screen.getByText("(not supported by this model)")).toBeInTheDocument();

    // If screen patch returns false on Apply, surface an explicit error instead of "Settings applied.".
    const failingScreenPatch = vi.fn(async () => false);
    rerender(
      <OwnServerPanel
        {...props}
        settings={settingsOf(raw(ownReady()))}
        onScreenPatch={failingScreenPatch}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(await screen.findByTestId("own-server-failure")).toHaveTextContent(
      "Server settings saved, but screenshot analysis could not be updated.",
    );
  });

  it("allows unchecking a previously saved non-embedding model on Memory search", () => {
    const base = ownReady();
    const baseEndpoint = base.endpoint as Raw;
    renderPanel(
      settingsOf(
        raw(
          ownReady({
            slot_providers: { text: "own_server", vision: "own_server", embedding: "own_server" },
            slots: {
              ...(base.slots as Raw),
              embedding: ownSlot({
                profile_id: "own_server.embedding",
                max_input_tokens: 8192,
                max_output_tokens: 1,
                max_batch_size: 16,
              }),
            },
            endpoint: {
              ...baseEndpoint,
              model_metadata: {
                "qwen4-35b-a3b": {
                  context_length: 524288,
                  max_completion_tokens: 32768,
                  capabilities: ["tools", "vision", "reasoning"],
                  status: "up",
                },
              },
            },
          }),
        ),
      ),
    );
    const staleToggle = screen.getByLabelText("qwen4-35b-a3b: Memory search");
    expect(staleToggle).toBeChecked();
    expect(staleToggle).toBeEnabled();
  });
});
