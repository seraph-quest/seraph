import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  LocalModelPackCard,
  LocalPackStatus,
  ManifestPinStatus,
  type LocalPacksInventoryPayload,
} from "./LocalModelPackCard";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import { AudioOwnership, CompanionState, HostPlatform, SettingsSection, ThemeMode } from "../types";
import { SettingsDrawer } from "./SettingsDrawer";
import { SetupWizardModal } from "./SetupWizardModal";

const SNAPSHOT: ChatSnapshot = {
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

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch,
    getSnapshot: () => SNAPSHOT,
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

function sampleInventory(overrides?: Partial<LocalPacksInventoryPayload>): LocalPacksInventoryPayload {
  return {
    default_provider: "near_tee",
    default_slots_disabled: true,
    opt_in_only: true,
    silent_fallback_to_near_ai: false,
    packs: [
      {
        pack_id: "llama-qwen2.5-3b-q4",
        display_name: "Qwen 2.5 3B Instruct (Q4_K_M, llama.cpp)",
        pin_status: ManifestPinStatus.Pinned,
        status: LocalPackStatus.Uninstalled,
        default_port: 18090,
        active_port: null,
        bind_host: "127.0.0.1",
        endpoint_url: null,
        context_length: 8192,
        model_filename: "qwen2.5-3b-instruct-q4_k_m.gguf",
        binary_sha256: "a".repeat(64),
        model_sha256: "b".repeat(64),
        binary_max_bytes: 134217728,
        model_max_bytes: 2500000000,
        custom_kernels: false,
        pid: null,
        error_code: null,
        error_message: null,
        blocked_reason: "local_pack_not_installed",
        fallback_to_near_ai: false,
        notes: "Standard llama-server only.",
      },
    ],
    local_onnx_bundles: [
      {
        model_id: "BAAI/bge-small-en-v1.5",
        bundle_slug: "baai-bge-small-en-v1.5",
        display_name: "BGE Small EN v1.5 (CPU ONNX, 384-dim)",
        pin_status: ManifestPinStatus.Pinned,
        status: LocalPackStatus.Uninstalled,
        dimension: 384,
        max_tokens: 512,
        license_id: "MIT",
        vram_mib: 0,
        cpu_only: true,
        lexical_fallback_when_uninstalled: true,
        runtime_available: false,
        bundle_sha256: "c".repeat(64),
        model_max_bytes: 167772160,
        tokenizer_max_bytes: 16777216,
        bundle_dir: null,
        error_code: null,
        error_message: null,
        fallback_to_near_ai: false,
      },
      {
        model_id: "intfloat/multilingual-e5-small",
        bundle_slug: "intfloat-multilingual-e5-small",
        display_name: "Multilingual E5 Small (CPU ONNX, 384-dim)",
        pin_status: ManifestPinStatus.Pinned,
        status: LocalPackStatus.Uninstalled,
        dimension: 384,
        max_tokens: 512,
        license_id: "MIT",
        vram_mib: 0,
        cpu_only: true,
        lexical_fallback_when_uninstalled: true,
        runtime_available: false,
        bundle_sha256: "d".repeat(64),
        model_max_bytes: 520000000,
        tokenizer_max_bytes: 32000000,
        bundle_dir: null,
        error_code: null,
        error_message: null,
        fallback_to_near_ai: false,
      },
    ],
    ...overrides,
  };
}

describe("LocalModelPackCard", () => {
  it("fails closed by default (mobileLocked=true) and fires zero fetches on paired mobile", () => {
    const apiFetch = vi.fn();
    const { rerender } = render(<LocalModelPackCard bridge={makeBridge(apiFetch)} />);
    expect(screen.getByTestId("local-model-pack-mobile-locked")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();

    rerender(<LocalModelPackCard bridge={makeBridge(apiFetch)} mobileLocked={null} />);
    expect(screen.getByTestId("local-model-pack-mobile-locked")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("renders NEAR AI notice, requires per-pack consent, and installs/starts/stops local pack", async () => {
    const inv = sampleInventory();
    const calls: Array<{ path: string; method: string; body: unknown }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const parsedBody = init?.body ? JSON.parse(String(init.body)) : null;
      calls.push({ path, method, body: parsedBody });
      if (method === "GET") {
        return jsonResp(inv);
      }
      if (path.endsWith("/local-packs/llama-qwen2.5-3b-q4/install")) {
        return jsonResp({
          ...inv.packs[0],
          status: LocalPackStatus.InstalledStopped,
          blocked_reason: "local_pack_stopped",
        });
      }
      if (path.endsWith("/local-packs/llama-qwen2.5-3b-q4/start")) {
        return jsonResp({
          ...inv.packs[0],
          status: LocalPackStatus.Running,
          active_port: 18090,
          endpoint_url: "http://127.0.0.1:18090/v1",
          pid: 4242,
          blocked_reason: null,
        });
      }
      if (path.endsWith("/local-packs/llama-qwen2.5-3b-q4/stop")) {
        return jsonResp({
          ...inv.packs[0],
          status: LocalPackStatus.InstalledStopped,
          active_port: null,
          endpoint_url: null,
          pid: null,
          blocked_reason: "local_pack_stopped",
        });
      }
      return jsonResp({ detail: "unexpected" }, 500);
    });

    render(<LocalModelPackCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);

    expect(await screen.findByTestId("local-model-pack-default-notice")).toBeTruthy();
    expect(screen.getByTestId("local-model-pack-default-notice").textContent).toContain(
      "NEAR AI stays default with slots disabled",
    );

    const installPackBtn = screen.getByRole("button", { name: "Install Pack" }) as HTMLButtonElement;
    expect(installPackBtn.disabled).toBe(true);

    fireEvent.click(screen.getByLabelText("Consent to install local model pack llama-qwen2.5-3b-q4"));
    expect(installPackBtn.disabled).toBe(false);

    fireEvent.click(installPackBtn);
    const startBtn = await screen.findByText("Start Server");
    expect(calls[1]).toEqual({
      path: "/api/model-fabric/local-packs/llama-qwen2.5-3b-q4/install",
      method: "POST",
      body: { consent_acknowledged: true },
    });

    fireEvent.click(startBtn);
    const stopBtn = await screen.findByText("Stop Server");
    expect(screen.getByText(/http:\/\/127\.0\.0\.1:18090\/v1/)).toBeTruthy();

    fireEvent.click(stopBtn);
    expect(await screen.findByText("Start Server")).toBeTruthy();
  });

  it("renders CPU VRAM/FTS5 notice, enforces per-bundle local_onnx consent, and encodes path segments", async () => {
    const inv = sampleInventory();
    const calls: Array<{ path: string; method: string; body: unknown }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const parsedBody = init?.body ? JSON.parse(String(init.body)) : null;
      calls.push({ path, method, body: parsedBody });
      if (method === "GET") {
        return jsonResp(inv);
      }
      if (path.endsWith("/local-onnx/BAAI/bge-small-en-v1.5/install")) {
        return jsonResp({
          ...inv.local_onnx_bundles[0],
          status: LocalPackStatus.InstalledStopped,
          bundle_dir: "/ws/models/local_onnx/baai-bge-small-en-v1.5",
        });
      }
      return jsonResp({ detail: "unexpected" }, 500);
    });

    render(<LocalModelPackCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);

    expect(await screen.findByText("0 MiB VRAM (CPU only)")).toBeTruthy();
    expect(screen.getByTestId("local-onnx-fallback-notice").textContent).toContain("lexical FTS5 fallback");

    const installOnnxBtns = screen.getAllByRole("button", { name: "Install Bundle" }) as HTMLButtonElement[];
    expect(installOnnxBtns[0].disabled).toBe(true);
    expect(installOnnxBtns[1].disabled).toBe(true);

    // Consent ONLY to BGE bundle; E5 bundle stays disabled!
    fireEvent.click(screen.getByLabelText("Consent to install local ONNX bundle BAAI/bge-small-en-v1.5"));
    expect(installOnnxBtns[0].disabled).toBe(false);
    expect(installOnnxBtns[1].disabled).toBe(true);

    fireEvent.click(installOnnxBtns[0]);
    expect(await screen.findByText("Uninstall Bundle")).toBeTruthy();
    expect(calls[calls.length - 1]).toEqual({
      path: "/api/model-fabric/local-onnx/BAAI/bge-small-en-v1.5/install",
      method: "POST",
      body: { consent_acknowledged: true },
    });
  });

  it("displays Awaiting reviewed SHA-256 pin badge and keeps Install disabled for pending_review manifests", async () => {
    const inv = sampleInventory();
    inv.packs[0] = {
      ...inv.packs[0],
      pin_status: ManifestPinStatus.PendingReview,
      binary_sha256: null,
      model_sha256: null,
      blocked_reason: "manifest_digest_unpinned",
    };
    inv.local_onnx_bundles = [
      {
        ...inv.local_onnx_bundles[0],
        pin_status: ManifestPinStatus.PendingReview,
        bundle_sha256: null,
      },
    ];

    const apiFetch = vi.fn(async () => jsonResp(inv));
    render(<LocalModelPackCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);

    const badges = await screen.findAllByText("Awaiting reviewed SHA-256 pin");
    expect(badges.length).toBe(2);
    expect((screen.getByRole("button", { name: "Install Pack" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Install Bundle" }) as HTMLButtonElement).disabled).toBe(true);
    expect(
      (screen.getByLabelText("Consent to install local model pack llama-qwen2.5-3b-q4") as HTMLInputElement).disabled,
    ).toBe(true);
  });

  it("displays a distinct TAMPERED / Integrity Error banner (never Uninstalled) for tampered packs and ONNX bundles", async () => {
    const inv = sampleInventory();
    inv.packs[0] = {
      ...inv.packs[0],
      status: LocalPackStatus.Tampered,
      error_code: "local_asset_sha256_mismatch",
      error_message: "Local model pack weights SHA-256 mismatch (tampered on disk)",
      blocked_reason: "local_asset_sha256_mismatch",
    };
    inv.local_onnx_bundles = [
      {
        ...inv.local_onnx_bundles[0],
        status: LocalPackStatus.Tampered,
        error_code: "local_asset_sha256_mismatch",
        error_message: "local_onnx bundle failed integrity verification",
      },
    ];

    const apiFetch = vi.fn(async () => jsonResp(inv));
    render(<LocalModelPackCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);

    const packAlert = await screen.findByTestId("local-pack-tampered-llama-qwen2.5-3b-q4");
    expect(packAlert.textContent).toContain("TAMPERED / Integrity Error");
    expect(packAlert.textContent).toContain("local_asset_sha256_mismatch");
    expect(screen.queryByRole("button", { name: "Start Server" })).toBeNull();
    expect(screen.queryByText("Uninstalled")).toBeNull();

    const onnxAlert = screen.getByTestId("local-onnx-tampered-baai-bge-small-en-v1.5");
    expect(onnxAlert.textContent).toContain("TAMPERED / Integrity Error");
    expect(screen.getByRole("button", { name: "Uninstall Corrupted Pack" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Uninstall Corrupted Bundle" })).toBeTruthy();
  });

  it("does not wedge busyKey/loading when mobileLocked flips false -> true -> false mid-mutation", async () => {
    const inv = sampleInventory();
    let mutationSignal: AbortSignal | null | undefined;
    const apiFetch = vi.fn((_path: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        mutationSignal = init.signal;
        return new Promise<Response>(() => {
          // hangs until mobileLocked flips to true and aborts it
        });
      }
      return Promise.resolve(jsonResp(inv));
    });

    const bridge = makeBridge(apiFetch);
    const { rerender } = render(<LocalModelPackCard bridge={bridge} mobileLocked={false} />);
    await screen.findByRole("button", { name: "Install Pack" });

    fireEvent.click(screen.getByLabelText("Consent to install local model pack llama-qwen2.5-3b-q4"));
    fireEvent.click(screen.getByRole("button", { name: "Install Pack" }));
    await waitFor(() => {
      expect(mutationSignal).toBeTruthy();
    });
    expect(mutationSignal?.aborted).toBe(false);

    // Flip to mobileLocked=true while POST is in-flight -> aborts and clears busy/loading.
    rerender(<LocalModelPackCard bridge={bridge} mobileLocked={true} />);
    expect(screen.getByTestId("local-model-pack-mobile-locked")).toBeTruthy();
    expect(mutationSignal?.aborted).toBe(true);

    // Flip back to mobileLocked=false -> reloads cleanly and controls are NOT wedged disabled!
    rerender(<LocalModelPackCard bridge={bridge} mobileLocked={false} />);
    const installBtnAfterUnlock = (await screen.findByRole("button", { name: "Install Pack" })) as HTMLButtonElement;
    expect(installBtnAfterUnlock.disabled).toBe(false);
    const refreshBtn = screen.getByRole("button", { name: "Refresh" }) as HTMLButtonElement;
    expect(refreshBtn.disabled).toBe(false);
  });

  it("rejects malformed payloads and aborts in-flight fetch on unmount", async () => {
    let capturedSignal: AbortSignal | null | undefined;
    const pending = new Promise<Response>(() => {
      // stays pending to test AbortController cleanup on unmount
    });
    const abortFetch = vi.fn((_path: string, init?: RequestInit) => {
      capturedSignal = init?.signal;
      return pending;
    });

    const { unmount } = render(<LocalModelPackCard bridge={makeBridge(abortFetch)} mobileLocked={false} />);
    await waitFor(() => {
      expect(abortFetch).toHaveBeenCalledTimes(1);
    });
    expect(capturedSignal?.aborted).toBe(false);
    unmount();
    expect(capturedSignal?.aborted).toBe(true);

    const malformedFetch = vi.fn(async () => jsonResp({ packs: "invalid" }));
    render(<LocalModelPackCard bridge={makeBridge(malformedFetch)} mobileLocked={false} />);
    const err = await screen.findByTestId("local-model-pack-error");
    expect(err.textContent).toContain("failed payload validation");
  });

  it("mounts inside SettingsDrawer Model tab and SetupWizardModal Step 1 with explicit mobileLocked", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/runtime/status") {
        return jsonResp({ effective_runtime: { inference_ready: false } });
      }
      if (path === "/api/model-fabric/local-packs") {
        return jsonResp(sampleInventory());
      }
      return jsonResp({});
    });

    const unlockedBridge = makeBridge(apiFetch);
    const { unmount } = render(
      <SettingsDrawer
        bridge={unlockedBridge}
        open
        section={SettingsSection.Model}
        onSectionChange={() => {}}
        onClose={() => {}}
      />,
    );
    expect(await screen.findByTestId("local-model-pack-card")).toBeTruthy();
    expect(screen.getByTestId("local-model-pack-default-notice")).toBeTruthy();
    expect(apiFetch.mock.calls.some(([p]) => String(p).includes("/install"))).toBe(false);
    unmount();

    const lockedApiFetch = vi.fn(async (_path: string) => jsonResp(sampleInventory()));
    const lockedBridge: SeraphHostBridge = {
      ...makeBridge(lockedApiFetch),
      getMobilePairingStatus: vi.fn(async () => ({
        configured: true,
        origin: "https://host.tail.ts.net",
        pairing_id_prefix: "pair-",
        paired_at: "2026-12-20T00:00:00Z",
      })),
    };
    render(
      <SetupWizardModal
        bridge={lockedBridge}
        snapshot={SNAPSHOT}
        edgeStatus={null}
        open
        onClose={() => {}}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByTestId("wizard-step-ai")).toBeTruthy();
    expect(await screen.findByTestId("local-model-pack-mobile-locked")).toBeTruthy();
    expect(lockedApiFetch.mock.calls.some(([p]) => String(p).includes("/api/model-fabric/local-packs"))).toBe(false);
  });

  it("SetupWizardModal resets mobileLocked on close and re-checks when reopened after pairing", async () => {
    let paired = false;
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/runtime/status") {
        return jsonResp({ effective_runtime: { inference_ready: false } });
      }
      if (path === "/api/model-fabric/local-packs") {
        return jsonResp(sampleInventory());
      }
      return jsonResp({});
    });
    const bridge: SeraphHostBridge = {
      ...makeBridge(apiFetch),
      getMobilePairingStatus: vi.fn(async () => ({
        configured: paired,
        origin: paired ? "https://host.tail.ts.net" : null,
        pairing_id_prefix: paired ? "pair-" : null,
        paired_at: paired ? "2026-12-20T00:00:00Z" : null,
      })),
    };

    const { rerender } = render(
      <SetupWizardModal bridge={bridge} snapshot={SNAPSHOT} edgeStatus={null} open onClose={() => {}} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByTestId("local-model-pack-card")).toBeTruthy();
    const callsBeforeClose = apiFetch.mock.calls.filter(([p]) =>
      String(p).includes("/api/model-fabric/local-packs"),
    ).length;
    expect(callsBeforeClose).toBe(1);

    // Close wizard, activate mobile pairing, then reopen -> must fail closed and NOT refetch local-packs.
    rerender(
      <SetupWizardModal bridge={bridge} snapshot={SNAPSHOT} edgeStatus={null} open={false} onClose={() => {}} />,
    );
    paired = true;
    rerender(
      <SetupWizardModal bridge={bridge} snapshot={SNAPSHOT} edgeStatus={null} open onClose={() => {}} />,
    );
    expect(await screen.findByTestId("local-model-pack-mobile-locked")).toBeTruthy();
    const callsAfterReopen = apiFetch.mock.calls.filter(([p]) =>
      String(p).includes("/api/model-fabric/local-packs"),
    ).length;
    expect(callsAfterReopen).toBe(callsBeforeClose);
  });
});
