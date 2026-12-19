import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ArtifactsDeskTab } from "./ArtifactsDeskTab";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  ThemeMode,
} from "../types";

const BASE_SNAPSHOT: ChatSnapshot = {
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

function makeBridge(
  apiFetch: SeraphHostBridge["apiFetch"],
  apiFetchBinary?: SeraphHostBridge["apiFetchBinary"],
): SeraphHostBridge {
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch,
    ...(apiFetchBinary ? { apiFetchBinary } : {}),
    getSnapshot: () => BASE_SNAPSHOT,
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

describe("ArtifactsDeskTab", () => {
  const createObjectURL = vi.fn(() => "blob:seraph-preview-1");
  const revokeObjectURL = vi.fn();

  beforeEach(() => {
    createObjectURL.mockClear();
    revokeObjectURL.mockClear();
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL,
      revokeObjectURL,
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("blocks fetches and renders locked state when mobileLocked is true or null", () => {
    const apiFetch = vi.fn();
    const bridge = makeBridge(apiFetch);

    const { rerender } = render(<ArtifactsDeskTab bridge={bridge} mobileLocked={null} />);
    expect(screen.getByTestId("artifacts-desk-loading")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();

    rerender(<ArtifactsDeskTab bridge={bridge} mobileLocked={true} />);
    expect(screen.getByTestId("artifacts-desk-mobile-locked")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("loads artifacts, previews raster images, rejects SVG, revokes blob URLs, and handles reanalyze errors above lists", async () => {
    let reanalyzeCalls = 0;
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/observer/screen-artifacts?limit=20") {
        return jsonResp({
          items: [
            {
              observation_id: "obs-folder",
              timestamp: "2026-12-19T12:00:00Z",
              app: "Preview",
              window_title: "Diagram.png",
              summary: "Saved screenshot",
              artifacts: {
                provider: "screenshot_folder",
                image_url: "/api/observer/screen-artifacts/obs-folder/image",
                analysis_url: "/api/observer/screen-artifacts/obs-folder/analysis",
                image_available: true,
              },
            },
            {
              observation_id: "obs-svg",
              timestamp: "2026-12-19T12:05:00Z",
              app: "Browser",
              window_title: "Unsafe.svg",
              artifacts: {
                provider: "paired_edge",
                image_url: "/api/observer/screen-artifacts/obs-svg/image",
                analysis_url: "/api/observer/screen-artifacts/obs-svg/analysis",
                image_available: true,
              },
            },
          ],
        });
      }
      if (path === "/api/observer/screen-artifacts/obs-folder/analysis") {
        return jsonResp({ provider: "screenshot_folder", summary: "Parsed diagram" });
      }
      if (path === "/api/observer/screen-artifacts/obs-folder/reanalyze" && init?.method === "POST") {
        reanalyzeCalls += 1;
        return jsonResp(
          {
            observation_id: "obs-folder",
            analysis: { semantic_status: "failed", semantic_error: "provider not configured" },
          },
          200,
        );
      }
      if (path === "/api/documents/builds?limit=20") {
        return jsonResp({ builds: [] });
      }
      if (path === "/api/capabilities/browser-interactions/jobs") {
        return jsonResp({ jobs: [] });
      }
      if (path === "/api/capabilities/browser-interactions/jobs/cleanup-candidates") {
        return jsonResp({ candidates: [] });
      }
      return jsonResp({}, 404);
    });

    const apiFetchBinary = vi.fn(async (path: string) => {
      if (path.includes("obs-folder")) {
        return new Response(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
          status: 200,
          headers: { "Content-Type": "image/png" },
        });
      }
      return new Response("<svg></svg>", {
        status: 200,
        headers: { "Content-Type": "image/svg+xml" },
      });
    });

    const { unmount } = render(
      <ArtifactsDeskTab bridge={makeBridge(apiFetch, apiFetchBinary)} mobileLocked={false} />,
    );

    expect(await screen.findByText("Diagram.png")).toBeTruthy();

    // Preview raster PNG
    fireEvent.click(screen.getAllByRole("button", { name: "Preview" })[0]);
    expect(await screen.findByAltText("Screen artifact obs-folder")).toBeTruthy();
    expect(createObjectURL).toHaveBeenCalledTimes(1);

    // Reanalyze error banner stays ABOVE non-empty list (recovery actions still mounted)
    fireEvent.click(screen.getByRole("button", { name: "Reanalyze" }));
    expect(await screen.findByTestId("screen-artifacts-error")).toBeTruthy();
    expect(reanalyzeCalls).toBe(1);
    expect(screen.getByText("Diagram.png")).toBeTruthy();

    // Previewing SVG is blocked and revokes previous blob URL
    fireEvent.click(screen.getAllByRole("button", { name: "Preview" })[1]);
    expect(await screen.findByText(/Blocked unsafe binary content type/i)).toBeTruthy();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:seraph-preview-1");

    unmount();
  });

  it("handles document build inspection/download and browser job close/cleanup payloads", async () => {
    const postCalls: Array<{ path: string; body: unknown }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        postCalls.push({ path, body: JSON.parse(String(init.body ?? "{}")) });
        return jsonResp({ status: "ok" });
      }
      if (path === "/api/observer/screen-artifacts?limit=20") {
        return jsonResp({ items: [] });
      }
      if (path === "/api/documents/builds?limit=20") {
        return jsonResp({
          builds: [
            {
              build_id: "b-1",
              build_ref: "document-build:b-1",
              revision: 2,
              state: "completed",
              goal_id: "g-1",
              task_id: "t-1",
            },
          ],
        });
      }
      if (path === "/api/documents/builds/b-1/preview") {
        return jsonResp({ title: "Quarterly Report" });
      }
      if (path === "/api/documents/builds/b-1/outputs") {
        return jsonResp({ pdf: { ready: true } });
      }
      if (path === "/api/capabilities/browser-interactions/jobs") {
        return jsonResp({
          jobs: [
            {
              job_id: "job-1",
              revision: 3,
              fencing_token: 7,
              status: "running",
              live: true,
            },
          ],
        });
      }
      if (path === "/api/capabilities/browser-interactions/jobs/cleanup-candidates") {
        return jsonResp({ candidates: [{ job_id: "job-stale" }] });
      }
      return jsonResp({}, 404);
    });

    const apiFetchBinary = vi.fn(async () =>
      new Response(new Uint8Array([0x25, 0x50, 0x44, 0x46]), {
        status: 200,
        headers: {
          "Content-Type": "application/pdf",
          "Content-Disposition": 'attachment; filename="report.pdf"',
        },
      }),
    );

    render(<ArtifactsDeskTab bridge={makeBridge(apiFetch, apiFetchBinary)} mobileLocked={false} />);

    // Document Builds tab
    fireEvent.click(await screen.findByRole("tab", { name: /Document Builds \(1\)/i }));
    expect(await screen.findByText("document-build:b-1")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Inspect" }));
    expect(await screen.findByTestId("document-build-detail")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Download PDF" }));
    expect(await screen.findByText("Downloaded report.pdf.")).toBeTruthy();
    expect(revokeObjectURL).toHaveBeenCalled();

    // Browser Jobs tab
    fireEvent.click(screen.getByRole("tab", { name: /Browser Jobs \(1\)/i }));
    expect(await screen.findByText("job-1")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => {
      expect(postCalls).toContainEqual({
        path: "/api/capabilities/browser-interactions/jobs/job-1/close",
        body: { expected_revision: 3, fencing_token: 7 },
      });
    });

    fireEvent.click(screen.getByRole("button", { name: "Cleanup" }));
    await waitFor(() => {
      expect(postCalls).toContainEqual({
        path: "/api/capabilities/browser-interactions/jobs/job-stale/cleanup",
        body: { cleanup_ack: true },
      });
    });
  });
});
