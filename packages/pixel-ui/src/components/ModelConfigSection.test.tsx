// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  ThemeMode,
  type ChatSnapshot,
  type SeraphHostBridge,
} from "../index";
import { ModelConfigSection } from "./ModelConfigSection";

afterEach(cleanup);

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
  const snapshot: ChatSnapshot = {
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
  return {
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.WebFallback,
    apiFetch,
    getSnapshot: () => snapshot,
    subscribe: () => () => {},
    sendMessage: vi.fn(async () => {}),
    selectSession: vi.fn(async () => {}),
    newSession: vi.fn(),
    refreshRuntimeStatus: vi.fn(async () => {}),
    setTheme: vi.fn(),
    startVoiceInput: vi.fn(async () => {}),
    stopVoiceInput: vi.fn(async () => {}),
    bargeIn: vi.fn(async () => {}),
    setSpeakEnabled: vi.fn(async () => {}),
  };
}

describe("ModelConfigSection", () => {
  it("performs only read-only GET on mount, fetches own-server models, and saves slots cleanly", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const onUpdated = vi.fn();

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      const body = typeof init?.body === "string" ? init.body : undefined;
      calls.push({ path, method, body });

      if (path === "/api/settings/model-fabric" && method === "GET") {
        return jsonResp({
          configuration_status: "ready",
          egress_revision: 5,
          own_server: {
            status: "not_configured",
            base_url: "",
            key_present: false,
            slot_providers: { text: "near_tee", vision: "near_tee" },
            slots: {},
          },
          near_tee: {
            configured: false,
            key_present: false,
            slots: { text: null, vision: null, embedding: null },
          },
        });
      }
      if (path === "/api/settings/model-fabric/own-server/check" && method === "POST") {
        return jsonResp({
          configuration_status: "ready",
          egress_revision: 5,
          own_server: {
            status: "configured",
            base_url: "http://127.0.0.1:18081/v1",
            key_present: false,
            slot_providers: { text: "near_tee", vision: "near_tee" },
            slots: {},
            endpoint: { models: ["qwen3-32b", "qwen3-vl-8b"] },
          },
          own_server_check: {
            base_url: "http://127.0.0.1:18081/v1",
            models: ["qwen3-32b", "qwen3-vl-8b"],
            latency_ms: 42,
          },
        });
      }
      if (path === "/api/settings/model-fabric" && method === "PUT") {
        return jsonResp({
          configuration_status: "ready",
          egress_revision: 6,
          own_server: {
            status: "ready",
            base_url: "http://127.0.0.1:18081/v1",
            key_present: true,
            slot_providers: { text: "own_server", vision: "own_server" },
            slots: {
              text: { model_id: "qwen3-32b", enabled: true, status: "ready" },
              vision: { model_id: "qwen3-vl-8b", enabled: true, status: "ready" },
            },
            endpoint: { models: ["qwen3-32b", "qwen3-vl-8b"] },
          },
        });
      }
      return jsonResp({}, 404);
    });

    render(<ModelConfigSection bridge={makeBridge(apiFetch)} onUpdated={onUpdated} />);

    await waitFor(() => expect(screen.getByTestId("own-server-config-panel")).toBeTruthy());
    // Zero live check/save calls on mount
    expect(calls).toHaveLength(1);
    expect(calls[0]).toEqual({ path: "/api/settings/model-fabric", method: "GET", body: undefined });

    // Enter base URL and optional API key, fetch models
    fireEvent.change(screen.getByLabelText("Own Server Base URL"), {
      target: { value: "http://127.0.0.1:18081/v1" },
    });
    const keyInput = screen.getByLabelText("Own Server API Key") as HTMLInputElement;
    fireEvent.change(keyInput, { target: { value: "sk-local-secret" } });
    fireEvent.click(screen.getByRole("button", { name: /Fetch Models/i }));

    await waitFor(() => expect(screen.getByTestId("model-config-notice").textContent).toContain("Found 2 models"));
    const checkCall = calls.find((c) => c.path === "/api/settings/model-fabric/own-server/check");
    expect(checkCall?.method).toBe("POST");
    expect(JSON.parse(checkCall!.body!)).toEqual({
      expected_policy_revision: 5,
      base_url: "http://127.0.0.1:18081/v1",
      api_key: "sk-local-secret",
    });

    // Enable Text & Vision slots, select models, check consent, save
    fireEvent.click(screen.getByLabelText("Use Own Server for Text"));
    fireEvent.change(screen.getByLabelText("Own Server Text Model"), {
      target: { value: "qwen3-32b" },
    });
    fireEvent.click(screen.getByLabelText("Use Own Server for Vision"));
    fireEvent.change(screen.getByLabelText("Own Server Vision Model"), {
      target: { value: "qwen3-vl-8b" },
    });
    fireEvent.click(screen.getByLabelText("Confirm own server data egress"));
    fireEvent.click(screen.getByRole("button", { name: /Save Own Server/i }));

    await waitFor(() => expect(onUpdated).toHaveBeenCalledTimes(1));
    const saveCall = calls.find((c) => c.path === "/api/settings/model-fabric" && c.method === "PUT");
    const savedBody = JSON.parse(saveCall!.body!);
    expect(savedBody.expected_policy_revision).toBe(5);
    expect(savedBody.own_server.base_url).toBe("http://127.0.0.1:18081/v1");
    expect(savedBody.own_server.api_key).toBe("sk-local-secret");
    expect(savedBody.own_server.slot_providers).toEqual({ text: "own_server", vision: "own_server" });
    expect(savedBody.own_server.slots.text.model_id).toBe("qwen3-32b");
    expect(savedBody.own_server.slots.vision.model_id).toBe("qwen3-vl-8b");
    // Secret input is cleared after save and never echoed
    expect(keyInput.value).toBe("");
    expect(screen.getByTestId("own-server-config-panel").textContent).not.toContain("sk-local-secret");
  });

  it("saves NEAR AI API key write-only and runs catalog check", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (path === "/api/settings/model-fabric" && method === "GET") {
        return jsonResp({
          configuration_status: "ready",
          egress_revision: 3,
          near_tee: {
            configured: false,
            key_present: false,
            slots: {
              text: { model_id: "z-ai/glm-5.3-flash", status: "configuration_required", reason_code: "near_tee_credential_required" },
            },
          },
        });
      }
      if (path === "/api/settings/model-fabric" && method === "PUT") {
        return jsonResp({
          configuration_status: "ready",
          egress_revision: 4,
          near_tee: {
            configured: true,
            key_present: true,
            slots: { text: { model_id: "z-ai/glm-5.3-flash", status: "ready" } },
          },
        });
      }
      if (path === "/api/settings/model-fabric/near-tee/catalog-check" && method === "POST") {
        return jsonResp({
          configuration_status: "ready",
          egress_revision: 4,
          near_tee: {
            configured: true,
            key_present: true,
            slots: { text: { model_id: "z-ai/glm-5.3-flash", status: "ready", catalog_receipt_current: true } },
          },
        });
      }
      return jsonResp({}, 404);
    });

    render(<ModelConfigSection bridge={makeBridge(apiFetch)} />);
    await waitFor(() => expect(screen.getByTestId("model-provider-tab-near")).toBeTruthy());

    fireEvent.click(screen.getByTestId("model-provider-tab-near"));
    await waitFor(() => expect(screen.getByTestId("near-tee-config-panel")).toBeTruthy());

    const keyInput = screen.getByLabelText("NEAR AI API Key") as HTMLInputElement;
    fireEvent.change(keyInput, { target: { value: "near-secret-key-xyz" } });
    fireEvent.click(screen.getByRole("button", { name: /Save NEAR Key/i }));

    await waitFor(() => expect(screen.getByTestId("model-config-notice").textContent).toContain("Saved NEAR AI API key"));
    expect(keyInput.value).toBe("");
    expect(screen.getByTestId("near-tee-config-panel").textContent).not.toContain("near-secret-key-xyz");

    fireEvent.click(screen.getByRole("button", { name: /Check Catalog/i }));
    await waitFor(() => expect(screen.getByTestId("model-config-notice").textContent).toContain("catalog check completed"));
    const catalogCall = calls.find((c) => c.path === "/api/settings/model-fabric/near-tee/catalog-check");
    expect(JSON.parse(catalogCall!.body!)).toEqual({ expected_policy_revision: 4 });
  });

  it("fails closed on unreadable config and makes zero calls when mobileLocked is true", async () => {
    const apiFetch = vi.fn(async () => jsonResp({ detail: "own_server_address_public" }, 400));
    const { rerender } = render(<ModelConfigSection bridge={makeBridge(apiFetch)} mobileLocked={true} />);
    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByTestId("model-config-section")).toBeNull();

    rerender(<ModelConfigSection bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    await waitFor(() => expect(screen.getByTestId("model-config-error").textContent).toContain("own_server_address_public"));
  });

  it("blocks mutations on degraded config and preserves temperature, reasoning_effort, allow_outdated_tcb, and honest consent label", async () => {
    const degradedFetch = vi.fn(async () =>
      jsonResp({ configuration_status: "degraded", egress_revision: 7 }),
    );
    const { unmount } = render(<ModelConfigSection bridge={makeBridge(degradedFetch)} />);
    await waitFor(() => expect(screen.getByText(/could not be read cleanly/i)).toBeTruthy());
    unmount();

    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const preserveFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (path === "/api/settings/model-fabric" && method === "GET") {
        return jsonResp({
          configuration_status: "ready",
          egress_revision: 9,
          own_server: {
            status: "ready",
            base_url: "http://gpu-box.ts.net:18081/v1",
            slot_providers: { text: "own_server", vision: "own_server" },
            slots: {
              text: { model_id: "qwen3-32b", enabled: true, temperature: 0.3, reasoning_effort: "medium" },
              vision: { model_id: "qwen3-vl-8b", enabled: true, temperature: 0.1, reasoning_effort: "none" },
            },
            endpoint: { models: ["qwen3-32b", "qwen3-vl-8b"] },
          },
          near_tee: {
            configured: true,
            key_present: true,
            allowlist: { text: ["custom/near-model-v1"] },
            slots: {
              text: {
                model_id: "custom/near-model-v1",
                enabled: true,
                temperature: 0.25,
                allow_outdated_tcb: true,
                status: "ready",
              },
            },
          },
        });
      }
      return jsonResp({
        configuration_status: "ready",
        egress_revision: 10,
        own_server: {
          status: "ready",
          base_url: "http://gpu-box.ts.net:18081/v1",
          slot_providers: { text: "own_server", vision: "own_server" },
          slots: {
            text: { model_id: "qwen3-32b", enabled: true, temperature: 0.3, reasoning_effort: "medium" },
            vision: { model_id: "qwen3-vl-8b", enabled: true, temperature: 0.1, reasoning_effort: "none" },
          },
          endpoint: { models: ["qwen3-32b", "qwen3-vl-8b"] },
        },
        near_tee: {
          configured: true,
          key_present: true,
          allowlist: { text: ["custom/near-model-v1"] },
          slots: {
            text: {
              model_id: "custom/near-model-v1",
              enabled: true,
              temperature: 0.25,
              allow_outdated_tcb: true,
              status: "ready",
            },
          },
        },
      });
    });

    render(<ModelConfigSection bridge={makeBridge(preserveFetch)} />);
    const consentLabel = await screen.findByTestId("own-server-consent-label");
    expect(consentLabel.textContent).toContain("chat text and screenshots");
    expect(consentLabel.textContent).toContain("unencrypted HTTP");
    expect(consentLabel.textContent).toContain("gpu-box.ts.net");

    fireEvent.click(screen.getByLabelText("Confirm own server data egress"));
    fireEvent.click(screen.getByRole("button", { name: /Save Own Server/i }));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT")).toBe(true));

    const ownSave = JSON.parse(calls.find((c) => c.method === "PUT")!.body!);
    expect(ownSave.own_server.slots.text.temperature).toBe(0.3);
    expect(ownSave.own_server.slots.text.reasoning_effort).toBe("medium");
    expect(ownSave.own_server.slots.vision.temperature).toBe(0.1);
    expect(ownSave.own_server.slots.vision.reasoning_effort).toBe("none");

    // Switch to NEAR tab and verify dynamic allowlist + preserved temperature & allow_outdated_tcb
    fireEvent.click(screen.getByTestId("model-provider-tab-near"));
    await waitFor(() => expect(screen.getByTestId("near-tee-config-panel")).toBeTruthy());
    const nearSelect = screen.getByLabelText("NEAR AI Text Model") as HTMLSelectElement;
    expect(nearSelect.value).toBe("custom/near-model-v1");

    fireEvent.click(screen.getByLabelText("Confirm NEAR plaintext disclosure"));
    fireEvent.click(screen.getByRole("button", { name: /Save NEAR Text Slot/i }));
    await waitFor(() => expect(calls.filter((c) => c.method === "PUT").length).toBe(2));

    const nearSave = JSON.parse(calls.filter((c) => c.method === "PUT")[1]!.body!);
    expect(nearSave.near_tee.slots.text.temperature).toBe(0.25);
    expect(nearSave.near_tee.slots.text.allow_outdated_tcb).toBe(true);
  });

  it("exposes WAI-ARIA tablist/tabpanel semantics and switches via pointer click and ArrowLeft/ArrowRight", async () => {
    const apiFetch = vi.fn(async () =>
      jsonResp({
        configuration_status: "ready",
        egress_revision: 1,
        own_server: { status: "not_configured", base_url: "" },
        near_tee: { configured: false, key_present: false, slots: {} },
      }),
    );

    render(<ModelConfigSection bridge={makeBridge(apiFetch)} />);
    const ownPanel = await screen.findByTestId("own-server-config-panel");

    const tablist = screen.getByRole("tablist", { name: "Model providers" });
    expect(tablist).toBeTruthy();

    const ownTab = screen.getByRole("tab", { name: "Your Own Server" });
    const nearTab = screen.getByRole("tab", { name: "NEAR AI" });

    expect(ownTab.getAttribute("type")).toBe("button");
    expect(nearTab.getAttribute("type")).toBe("button");
    expect(ownTab.getAttribute("aria-selected")).toBe("true");
    expect(nearTab.getAttribute("aria-selected")).toBe("false");
    expect(ownTab.getAttribute("tabindex")).toBe("0");
    expect(nearTab.getAttribute("tabindex")).toBe("-1");
    expect(ownPanel.getAttribute("role")).toBe("tabpanel");
    expect(ownTab.getAttribute("aria-controls")).toBe(ownPanel.id);
    expect(ownPanel.getAttribute("aria-labelledby")).toBe(ownTab.id);

    // Full pointer click sequence on the child <span> inside the NEAR AI tab button
    const nearLabelSpan = nearTab.querySelector("span");
    expect(nearLabelSpan).toBeTruthy();
    fireEvent.mouseDown(nearLabelSpan!);
    fireEvent.mouseUp(nearLabelSpan!);
    fireEvent.click(nearLabelSpan!);

    const nearPanel = await screen.findByTestId("near-tee-config-panel");
    expect(ownTab.getAttribute("aria-selected")).toBe("false");
    expect(nearTab.getAttribute("aria-selected")).toBe("true");
    expect(ownTab.getAttribute("tabindex")).toBe("-1");
    expect(nearTab.getAttribute("tabindex")).toBe("0");
    expect(nearPanel.getAttribute("role")).toBe("tabpanel");
    expect(nearTab.getAttribute("aria-controls")).toBe(nearPanel.id);
    expect(nearPanel.getAttribute("aria-labelledby")).toBe(nearTab.id);

    // Full pointer click sequence on the Own Server tab button itself
    fireEvent.mouseDown(ownTab);
    fireEvent.mouseUp(ownTab);
    fireEvent.click(ownTab);
    await waitFor(() => expect(screen.getByTestId("own-server-config-panel")).toBeTruthy());
    expect(ownTab.getAttribute("aria-selected")).toBe("true");
    expect(nearTab.getAttribute("aria-selected")).toBe("false");

    // Keyboard ArrowRight switches to NEAR AI and moves focus
    ownTab.focus();
    fireEvent.keyDown(ownTab, { key: "ArrowRight" });
    await waitFor(() => expect(screen.getByTestId("near-tee-config-panel")).toBeTruthy());
    expect(document.activeElement).toBe(nearTab);
    expect(nearTab.getAttribute("aria-selected")).toBe("true");
    expect(nearTab.getAttribute("tabindex")).toBe("0");

    // Keyboard ArrowLeft switches back to Your Own Server and moves focus
    fireEvent.keyDown(nearTab, { key: "ArrowLeft" });
    await waitFor(() => expect(screen.getByTestId("own-server-config-panel")).toBeTruthy());
    expect(document.activeElement).toBe(ownTab);
    expect(ownTab.getAttribute("aria-selected")).toBe("true");
    expect(ownTab.getAttribute("tabindex")).toBe("0");
  });

  it("supports NEAR vision/embedding slots, allow_outdated_tcb toggle, and amber disclosure banner", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      return jsonResp({
        configuration_status: "ready",
        egress_revision: 12,
        near_tee: {
          configured: true,
          key_present: true,
          tcb_status: "OutOfDate",
          tee_verified: false,
          amber_disclosure: "NEAR reports out-of-date security firmware; admitted via operator override (tee_verified=false).",
          allowlist: {
            text: ["z-ai/glm-5.3-flash"],
            vision: ["Qwen/Qwen3-VL-30B-A3B-Instruct"],
            embedding: ["Qwen/Qwen3-Embedding-0.6B"],
          },
          slots: {
            text: {
              model_id: "z-ai/glm-5.3-flash",
              enabled: true,
              allow_outdated_tcb: false,
              tcb_status: "OutOfDate",
              tee_verified: false,
              status: "ready",
            },
            vision: null,
            embedding: null,
          },
        },
      });
    });

    render(<ModelConfigSection bridge={makeBridge(apiFetch)} />);
    await waitFor(() => expect(screen.getByTestId("model-provider-tab-near")).toBeTruthy());
    fireEvent.click(screen.getByTestId("model-provider-tab-near"));

    const banner = await screen.findByTestId("near-outdated-tcb-banner");
    expect(banner.textContent).toContain("tee_verified=false");
    expect(banner.textContent).toContain("OutOfDate");

    // Toggle allow_outdated_tcb and save text slot
    fireEvent.click(screen.getByTestId("near-allow-outdated-tcb-toggle"));
    fireEvent.click(screen.getByLabelText("Confirm NEAR plaintext disclosure"));
    fireEvent.click(screen.getByRole("button", { name: /Save NEAR Text Slot/i }));
    await waitFor(() => expect(calls.filter((c) => c.method === "PUT").length).toBe(1));
    const textSave = JSON.parse(calls.filter((c) => c.method === "PUT")[0]!.body!);
    expect(textSave.near_tee.slots.text.allow_outdated_tcb).toBe(true);

    // Save vision slot with screenshot_plaintext_egress_acknowledged
    fireEvent.click(screen.getByLabelText("Confirm NEAR screenshot plaintext disclosure"));
    fireEvent.click(screen.getByRole("button", { name: /Save NEAR Vision Slot/i }));
    await waitFor(() => expect(calls.filter((c) => c.method === "PUT").length).toBe(2));
    const visionSave = JSON.parse(calls.filter((c) => c.method === "PUT")[1]!.body!);
    expect(visionSave.near_tee.slots.vision.model_id).toBe("Qwen/Qwen3-VL-30B-A3B-Instruct");
    expect(visionSave.near_tee.slots.vision.screenshot_plaintext_egress_acknowledged).toBe(true);

    // Save embedding slot with plaintext_provider_egress_acknowledged
    fireEvent.click(screen.getByLabelText("Confirm NEAR embedding plaintext disclosure"));
    fireEvent.click(screen.getByRole("button", { name: /Save NEAR Embedding Slot/i }));
    await waitFor(() => expect(calls.filter((c) => c.method === "PUT").length).toBe(3));
    const embSave = JSON.parse(calls.filter((c) => c.method === "PUT")[2]!.body!);
    expect(embSave.near_tee.slots.embedding.model_id).toBe("Qwen/Qwen3-Embedding-0.6B");
    expect(embSave.near_tee.slots.embedding.plaintext_provider_egress_acknowledged).toBe(true);
  });
});
