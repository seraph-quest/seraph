import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CommunicationTonePreset,
  CompanionState,
  HostPlatform,
  StarterPackAvailability,
  ThemeMode,
} from "../types";
import { DEFAULT_EDGE_STATUS, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import { ArmoryView } from "./ArmoryView";
import { CodexView } from "./CodexView";
import { FloatingHudView } from "./FloatingHudView";
import { SanctumView } from "./SanctumView";

function makeSnapshot(overrides: Partial<ChatSnapshot> = {}): ChatSnapshot {
  return {
    messages: [],
    sessions: [],
    sessionId: null,
    connected: true,
    busy: false,
    runtimeStatus: { ready: true, label: "Ready" },
    theme: ThemeMode.Paper,
    speakEnabled: true,
    voiceState: CompanionState.Idle,
    voiceRms: 0,
    partialTranscript: "",
    voiceError: null,
    ...overrides,
  };
}

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"], overrides: Partial<SeraphHostBridge> = {}): SeraphHostBridge {
  return {
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.WebFallback,
    getSnapshot: () => makeSnapshot(),
    subscribe: () => () => {},
    apiFetch,
    sendMessage: vi.fn(async () => {}),
    newSession: vi.fn(),
    selectSession: vi.fn(async () => {}),
    setTheme: vi.fn(),
    setSpeakEnabled: vi.fn(async () => {}),
    startVoiceInput: vi.fn(async () => {}),
    stopVoiceInput: vi.fn(async () => {}),
    bargeIn: vi.fn(async () => {}),
    refreshRuntimeStatus: vi.fn(async () => {}),
    ...overrides,
  };
}

describe("Slice 10 consumer UX: prompt chips, starter packs, CAS tone presets, plain errors", () => {
  it("renders quick-start prompt chips disabled when unready and sends on explicit click when ready", async () => {
    const sendMessage = vi.fn(async () => {});
    const apiFetch = vi.fn(async () => new Response(JSON.stringify([]), { status: 200 }));
    const bridge = makeBridge(apiFetch, { sendMessage });

    const { rerender } = render(
      <SanctumView
        bridge={bridge}
        snapshot={makeSnapshot({
          connected: false,
          runtimeStatus: { ready: false, label: "Setup Needed" },
          voiceError: "Voice socket failed: HTTP error: 502 Bad Gateway",
        })}
      />,
    );

    const chipsBox = screen.getByTestId("quick-start-prompts");
    for (const btn of within(chipsBox).getAllByRole("button")) {
      expect(btn).toBeDisabled();
    }
    expect(sendMessage).not.toHaveBeenCalled();

    // Humanized error title + expandable Details containing raw message.
    const errBox = screen.getByTestId("sanctum-voice-error");
    expect(errBox).toHaveTextContent("Server Temporarily Unavailable");
    expect(within(errBox).getByText("Details")).toBeInTheDocument();
    expect(errBox).toHaveTextContent("Voice socket failed: HTTP error: 502 Bad Gateway");

    rerender(<SanctumView bridge={bridge} snapshot={makeSnapshot()} />);
    fireEvent.click(screen.getByRole("button", { name: "Morning check-in" }));
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith(
        expect.stringMatching(/morning check-in/i),
      );
    });
  });

  it("renders Starter Packs with transparent install/approval status and surfaces partial results honestly", async () => {
    let activated = false;
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/capabilities/overview") {
        return new Response(
          JSON.stringify({
            starter_packs: [
              {
                name: "research-briefing",
                label: "Research Briefing",
                description: "Enable web research helpers and brief workflow.",
                skills: ["web-briefing"],
                workflows: ["web-brief-to-file"],
                install_items: ["http-request"],
                missing_install_items: ["http-request"],
                blocked_skills: [],
                blocked_workflows: [],
                availability: StarterPackAvailability.Partial,
              },
            ],
          }),
          { status: 200 },
        );
      }
      if (path === "/api/capabilities/starter-packs/research-briefing/activate" && init?.method === "POST") {
        activated = true;
        return new Response(
          JSON.stringify({
            overview: {
              starter_packs: [
                {
                  name: "research-briefing",
                  label: "Research Briefing",
                  description: "Enable web research helpers and brief workflow.",
                  skills: ["web-briefing"],
                  workflows: ["web-brief-to-file"],
                  install_items: ["http-request"],
                  missing_install_items: ["http-request"],
                  blocked_skills: [],
                  blocked_workflows: [],
                  availability: StarterPackAvailability.Partial,
                },
              ],
            },
          }),
          { status: 200 },
        );
      }
      if (path === "/api/mcp/servers") return new Response(JSON.stringify({ servers: {} }), { status: 200 });
      if (path === "/api/skills") return new Response(JSON.stringify({ skills: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    });

    const bridge = makeBridge(apiFetch, {
      platform: HostPlatform.TauriMacos,
      getEdgeStatus: vi.fn(async () => ({ ...DEFAULT_EDGE_STATUS, platform: HostPlatform.TauriMacos })),
    });

    render(<ArmoryView bridge={bridge} currentTheme={ThemeMode.Paper} />);

    // Plain-language STT options replace raw engine jargon on Nodes & Hardware.
    await waitFor(() => expect(screen.getByText("Fast On-Device (Mac)")).toBeInTheDocument());
    expect(screen.getByText("Apple Speech (On-Device)")).toBeInTheDocument();
    expect(screen.getByText("Seraph Server Voice")).toBeInTheDocument();

    // Switch to Starter Packs subtab for uniform responsive card grid.
    fireEvent.click(screen.getByTestId("system-tab-starter-packs"));
    const card = await screen.findByTestId("starter-packs-card");
    expect(card).toHaveTextContent("Research Briefing");
    expect(card).toHaveTextContent("Requires install/approval: Fetch webpage");

    fireEvent.click(within(card).getByRole("button", { name: "Activate Pack" }));
    await waitFor(() => {
      expect(activated).toBe(true);
      expect(card).toHaveTextContent(/partially enabled/i);
    });
  });

  it("surfaces starter-pack 409 approval_required as approval guidance rather than revision conflict", async () => {
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/capabilities/overview") {
        return new Response(
          JSON.stringify({
            starter_packs: [
              {
                name: "research-briefing",
                label: "Research Briefing",
                description: "Enable web research helpers and brief workflow.",
                skills: ["web-briefing"],
                workflows: ["web-brief-to-file"],
                install_items: ["http-request"],
                missing_install_items: ["http-request"],
                blocked_skills: [],
                blocked_workflows: [],
                availability: StarterPackAvailability.Partial,
              },
            ],
          }),
          { status: 200 },
        );
      }
      if (path === "/api/capabilities/starter-packs/research-briefing/activate" && init?.method === "POST") {
        return new Response(
          JSON.stringify({
            detail: {
              type: "approval_required",
              approval_id: "appr-1",
              message: "Approve installing http-request.\n\nApprove it first, then retry the extension action.",
            },
          }),
          { status: 409 },
        );
      }
      if (path === "/api/mcp/servers") return new Response(JSON.stringify({ servers: {} }), { status: 200 });
      if (path === "/api/skills") return new Response(JSON.stringify({ skills: [] }), { status: 200 });
      return new Response(JSON.stringify({}), { status: 200 });
    });

    const bridge = makeBridge(apiFetch, {
      platform: HostPlatform.TauriMacos,
      getEdgeStatus: vi.fn(async () => ({ ...DEFAULT_EDGE_STATUS, platform: HostPlatform.TauriMacos })),
    });

    render(<ArmoryView bridge={bridge} currentTheme={ThemeMode.Paper} />);
    fireEvent.click(screen.getByTestId("system-tab-starter-packs"));
    const card = await screen.findByTestId("starter-packs-card");
    fireEvent.click(within(card).getByRole("button", { name: "Activate Pack" }));

    await waitFor(() => {
      const alert = within(card).getByRole("alert");
      expect(alert).toHaveTextContent(/Approval required before activating Research Briefing/i);
      expect(alert).toHaveTextContent(/Approve installing http-request/i);
      expect(alert).not.toHaveTextContent(/changed since you opened it/i);
    });
  });

  it("hides Try Again for management_only and consent blocks in both Sanctum and Floating HUD", () => {
    for (const msg of ["management_only_node_missing", "consent required for microphone"]) {
      const expandToConsole = vi.fn(async () => {});
      const bridge = makeBridge(vi.fn(async () => new Response(JSON.stringify([]), { status: 200 })), {
        expandToConsole,
      });
      const snap = makeSnapshot({ voiceError: msg });

      const sanctum = render(<SanctumView bridge={bridge} snapshot={snap} />);
      expect(within(screen.getByTestId("sanctum-voice-error")).queryByRole("button", { name: "Try Again" })).not.toBeInTheDocument();
      sanctum.unmount();

      const hud = render(<FloatingHudView bridge={bridge} snapshot={snap} />);
      expect(screen.queryByRole("button", { name: "Try Again" })).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Open Console" })).toBeInTheDocument();
      hud.unmount();
    }
  });

  it("previews communication tone presets before saving, disables Save on 409 conflict, reloads revision, and humanizes non-409 errors", async () => {
    let profileCalls = 0;
    const sentRevisions: string[] = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/user/profile") {
        profileCalls += 1;
        return new Response(
          JSON.stringify({
            name: "Alex",
            soul_sections: { Identity: "- Name: Alex" },
            soul_revision: profileCalls === 1 ? "rev-aaaaaaaaaaaaaaaa" : "rev-bbbbbbbbbbbbbbbb",
            communication_tone_preset: CommunicationTonePreset.CalmDirect,
          }),
          { status: 200 },
        );
      }
      if (path === "/api/user/profile/tone" && init?.method === "PUT") {
        const body = JSON.parse(String(init.body || "{}")) as { expected_revision?: string };
        sentRevisions.push(String(body.expected_revision));
        if (sentRevisions.length === 1) {
          return new Response(
            JSON.stringify({
              detail: { code: "revision_conflict", current_revision: "rev-bbbbbbbbbbbbbbbb" },
            }),
            { status: 409 },
          );
        }
        if (sentRevisions.length === 2) {
          return new Response(
            JSON.stringify({
              name: "Alex",
              soul_sections: { Identity: "- Name: Alex" },
              soul_revision: "rev-cccccccccccccccc",
              communication_tone_preset: CommunicationTonePreset.LightRpgCompanion,
            }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ detail: "Service unavailable" }), { status: 503 });
      }
      return new Response(JSON.stringify({ records: [] }), { status: 200 });
    });

    const bridge = makeBridge(apiFetch);
    render(<CodexView bridge={bridge} />);

    const picker = await screen.findByTestId("tone-preset-picker");
    expect(screen.getByText("What Seraph Knows")).toBeInTheDocument();
    expect(screen.queryByText(/soul\.md/i)).not.toBeInTheDocument();

    fireEvent.click(within(picker).getByRole("radio", { name: "Light RPG Companion" }));
    expect(screen.getByTestId("tone-preset-preview")).toHaveTextContent(/top quest today/i);

    fireEvent.click(within(picker).getByRole("button", { name: "Save Style" }));
    await waitFor(() => {
      expect(within(picker).getByRole("alert")).toHaveTextContent(/changed elsewhere/i);
      expect(within(picker).getByRole("button", { name: "Save Style" })).toBeDisabled();
      expect(within(picker).getByRole("button", { name: "Reload Profile" })).toBeInTheDocument();
    });

    // Clicking another radio while conflicted must not clear conflict or re-enable Save Style.
    fireEvent.click(within(picker).getByRole("radio", { name: "Warm Coach" }));
    expect(within(picker).getByRole("button", { name: "Save Style" })).toBeDisabled();

    // Reloading fetches fresh revision and re-enables Save Style.
    fireEvent.click(within(picker).getByRole("button", { name: "Reload Profile" }));
    await waitFor(() => {
      expect(within(picker).getByRole("button", { name: "Save Style" })).toBeEnabled();
    });

    fireEvent.click(within(picker).getByRole("radio", { name: "Light RPG Companion" }));
    fireEvent.click(within(picker).getByRole("button", { name: "Save Style" }));
    await waitFor(() => {
      expect(within(picker).getByRole("status")).toHaveTextContent(/Saved "Light RPG Companion" style/i);
    });
    expect(sentRevisions).toEqual(["rev-aaaaaaaaaaaaaaaa", "rev-bbbbbbbbbbbbbbbb"]);

    // Non-409 error is humanized and rendered with role="alert".
    fireEvent.click(within(picker).getByRole("button", { name: "Save Style" }));
    await waitFor(() => {
      expect(within(picker).getByRole("alert")).toHaveTextContent(/server is starting up or unreachable/i);
    });
  });

  it("renders compact Web notice card with Setup Wizard CTA on Web Nodes & Hardware subtab", async () => {
    const onRunSetupWizard = vi.fn();
    const apiFetch = vi.fn(async () => new Response(JSON.stringify({}), { status: 200 }));
    const bridge = makeBridge(apiFetch, {
      platform: HostPlatform.Web,
      getEdgeStatus: vi.fn(async () => ({ ...DEFAULT_EDGE_STATUS, platform: HostPlatform.Web })),
    });

    render(
      <ArmoryView
        bridge={bridge}
        currentTheme={ThemeMode.Paper}
        onRunSetupWizard={onRunSetupWizard}
      />,
    );

    const notice = await screen.findByTestId("web-hardware-notice");
    expect(notice).toHaveTextContent(/Running in the web browser/i);
    expect(screen.queryByTestId("native-edge-panel")).not.toBeInTheDocument();

    fireEvent.click(within(notice).getByRole("button", { name: "Run Setup Wizard" }));
    expect(onRunSetupWizard).toHaveBeenCalledTimes(1);
  });
});
