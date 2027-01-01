// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  SettingsSection,
  ThemeMode,
  type ChatSnapshot,
  type SeraphHostBridge,
} from "../index";
import {
  ProactiveReadinessState,
  parseProactiveReadinessPayload,
} from "./ProactiveReadinessCard";
import {
  DossierActionCardKind,
  DossierActionCardRiskTier,
  MarkdownBlockKind,
  ResearchRoutinesPanel,
  parseSafeMarkdownBlocks,
  type SignalBlueprintInstance,
} from "./ResearchRoutinesPanel";

afterEach(cleanup);

function makeBridge(overrides: Partial<SeraphHostBridge> = {}): SeraphHostBridge {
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
    ttsWarning: null,
    hudVisible: false,
    vpnStatus: null,
  };
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch: vi.fn(async () => new Response(JSON.stringify({}), { status: 200 })),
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
    ...overrides,
  };
}

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("ResearchRoutinesPanel", () => {
  it("parses markdown into safe plain-text blocks without HTML interpretation", () => {
    const blocks = parseSafeMarkdownBlocks(
      "# Daily Dossier\n## Summary\n### Section\n- Item <script>alert(1)</script>\nPlain text line",
    );
    expect(blocks).toEqual([
      { kind: MarkdownBlockKind.Heading1, text: "Daily Dossier" },
      { kind: MarkdownBlockKind.Heading2, text: "Summary" },
      { kind: MarkdownBlockKind.Heading3, text: "Section" },
      { kind: MarkdownBlockKind.Bullet, text: "Item <script>alert(1)</script>" },
      { kind: MarkdownBlockKind.Paragraph, text: "Plain text line" },
    ]);
  });

  it("loads templates, instances, and dossiers; creates and toggles blueprints; builds daily dossier and saves local draft", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    let instances: SignalBlueprintInstance[] = [
      {
        instance_id: "inbox-daily",
        template_id: "blueprint.research.inbox_capture_digest.v1",
        template_version: "1.0.0",
        name: "Inbox Daily Digest",
        enabled: true,
        input_values: { tags: ["research"] },
        created_at: "2026-12-22T08:00:00Z",
        updated_at: "2026-12-22T08:00:00Z",
      },
    ];
    let dossiers = [
      {
        dossier_id: "dossier-2026-12-22-abc123def456",
        dossier_date: "2026-12-22",
        title: "Daily Work & Research Dossier (2026-12-22)",
        generated_at: "2026-12-22T08:15:00Z",
        push_summary: "2026-12-22: 2 new signal(s) across 1 section(s).",
        sections: [
          {
            section_id: "sec_inbox",
            title: "Inbox Captures",
            source_kind: "inbox_capture",
            items: [{ title: "TEE Paper <img src=x onerror=alert(1)>" }],
            synthesis: null,
          },
        ],
        action_cards: [
          {
            card_id: "card_local_draft",
            kind: DossierActionCardKind.LocalUnsentDraft,
            risk_tier: DossierActionCardRiskTier.SessionLowRisk,
            title: "Draft follow-up notes",
            summary: "2 changed items eligible for local unsent draft.",
            delivery_policy: "session_low_risk_draft",
            requires_exact_digest_approval: false,
            source_ref: "inbox-daily",
          },
          {
            card_id: "card_ext_approval",
            kind: DossierActionCardKind.ExternalWriteApproval,
            risk_tier: DossierActionCardRiskTier.ExactDigestApproval,
            title: "Approve external publish",
            summary: "Requires exact-digest operator approval.",
            delivery_policy: "exact_digest_approval",
            requires_exact_digest_approval: true,
            source_ref: "mcp-leitro",
          },
        ],
        blueprint_receipt_count: 1,
        inbox_capture_count: 1,
        changed_signal_count: 2,
        synthesizer_invoked: false,
      },
    ];

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      const bodyStr = typeof init?.body === "string" ? init.body : undefined;
      calls.push({ path, method, body: bodyStr });

      if (path === "/api/signals/blueprints/templates" && method === "GET") {
        return jsonResp({
          templates: [
            {
              template_id: "blueprint.research.inbox_capture_digest.v1",
              version: "1.0.0",
              name: "Inbox Capture Daily Digest",
              description: "Deduplicates inbox captures.",
              signal_adapter: "inbox_capture",
              delivery_policy: "session_low_risk_draft",
              input_slots: [{ name: "tags", input_type: "string_list", required: false, default: [] }],
            },
          ],
        });
      }
      if (path === "/api/signals/blueprints" && method === "GET") {
        return jsonResp({ instances });
      }
      if (path === "/api/signals/blueprints" && method === "POST") {
        const parsed = JSON.parse(bodyStr ?? "{}") as { instance_id: string; template_id: string; name: string };
        const created = {
          instance_id: parsed.instance_id,
          template_id: parsed.template_id,
          template_version: "1.0.0",
          name: parsed.name,
          enabled: true,
          input_values: {},
          created_at: "2026-12-22T09:00:00Z",
          updated_at: "2026-12-22T09:00:00Z",
        };
        instances = [...instances, created];
        return jsonResp({ instance: created });
      }
      if (path === "/api/signals/blueprints/inbox-daily" && method === "PATCH") {
        const parsed = JSON.parse(bodyStr ?? "{}") as { enabled: boolean };
        instances = instances.map((i) => (i.instance_id === "inbox-daily" ? { ...i, enabled: parsed.enabled } : i));
        return jsonResp({ instance: instances[0] });
      }
      if (path === "/api/signals/dossiers" && method === "GET") {
        return jsonResp({ dossiers });
      }
      if (path === "/api/signals/dossiers/dossier-2026-12-22-abc123def456/markdown" && method === "GET") {
        return jsonResp({
          dossier_id: "dossier-2026-12-22-abc123def456",
          markdown: "# Daily Work & Research Dossier (2026-12-22)\n- TEE Paper <img src=x onerror=alert(1)>",
        });
      }
      if (path === "/api/signals/dossiers/run-daily" && method === "POST") {
        return jsonResp({
          dossier: dossiers[0],
          markdown: "# Daily Work & Research Dossier (2026-12-22)\n- Fresh daily build",
          evaluated_instance_count: 1,
          skipped_instance_count: 0,
          failed_instances: [],
          source_receipts: [
            {
              instance_id: "leitro-digest",
              template_id: "blueprint.research.mcp_knowledge_digest.v1",
              adapter_kind: "mcp_read_snapshot",
              source_id: "mcp:leitro-research/list_notes",
              status: "collected",
              item_count: 3,
              detail: "Collected 3 item(s) from mcp:leitro-research/list_notes.",
              collected_at: "2026-12-22T09:00:00Z",
            },
          ],
          telegram: {
            status: "skipped_not_paired",
            dossier_date: "2026-12-22",
            dossier_id: dossiers[0].dossier_id,
            idempotency_key: "research-dossier-daily:2026-12-22",
            reason: "telegram_pairing_not_active",
          },
        });
      }
      if (path === "/api/drafts/local" && method === "POST") {
        return jsonResp({ draft_id: "draft_0123456789abcdef0123456789abcdef" }, 201);
      }
      return jsonResp({}, 404);
    });

    const { container } = render(<ResearchRoutinesPanel bridge={makeBridge({ apiFetch })} />);

    // Loaded instance, dossier, and safe escaped markdown (no <img> element injected!)
    await waitFor(() => expect(screen.getByTestId("blueprint-instance-inbox-daily")).toBeTruthy());
    await waitFor(() => expect(screen.getByTestId("dossier-markdown-viewer")).toBeTruthy());
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByTestId("dossier-markdown-blocks").textContent).toContain("<img src=x onerror=alert(1)>");

    // Governance badges & honest action card controls
    const localCard = screen.getByTestId("dossier-action-card-card_local_draft");
    expect(within(localCard).getByText("Local draft only")).toBeTruthy();
    expect(within(localCard).getByText(/SESSION_LOW_RISK/)).toBeTruthy();
    fireEvent.click(within(localCard).getByRole("button", { name: "Save Local Unsent Draft" }));
    await waitFor(() => {
      const draftCall = calls.find((c) => c.path === "/api/drafts/local" && c.method === "POST");
      expect(draftCall).toBeTruthy();
      const payload = JSON.parse(draftCall!.body!);
      expect(payload.auto_send).toBe(false);
      expect(payload.delivery_mode).toBe("local_draft_only");
    });

    // Exact-digest approval card has NO fake execute button and displays governance note
    const approvalCard = screen.getByTestId("dossier-action-card-card_ext_approval");
    expect(within(approvalCard).getByText("Needs your approval")).toBeTruthy();
    expect(within(approvalCard).queryAllByRole("button")).toHaveLength(0);
    expect(within(approvalCard).getByTestId("card-governance-note-card_ext_approval").textContent).toMatch(
      /Waits for your explicit approval/i,
    );
    expect(within(approvalCard).getByTestId("card-governance-note-card_ext_approval").textContent).toMatch(
      /exact-digest operator approval required/i,
    );

    // Toggle blueprint instance enabled -> disabled
    const instRow = screen.getByTestId("blueprint-instance-inbox-daily");
    fireEvent.click(within(instRow).getByRole("button", { name: "Disable" }));
    await waitFor(() => {
      const patchCall = calls.find((c) => c.path === "/api/signals/blueprints/inbox-daily" && c.method === "PATCH");
      expect(JSON.parse(patchCall!.body!)).toEqual({ enabled: false });
    });

    // Create a new blueprint instance
    fireEvent.change(screen.getByLabelText("Blueprint instance name"), {
      target: { value: "Morning AI Radar" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Create Blueprint/i }));
    await waitFor(() => {
      const createCall = calls.find((c) => c.path === "/api/signals/blueprints" && c.method === "POST");
      expect(createCall).toBeTruthy();
      const payload = JSON.parse(createCall!.body!);
      expect(payload.instance_id).toBe("morning-ai-radar");
      expect(payload.name).toBe("Morning AI Radar");
    });

    // Click Build Daily Dossier
    fireEvent.click(screen.getByRole("button", { name: /Build Daily Dossier/i }));
    await waitFor(() => {
      const runCall = calls.find((c) => c.path === "/api/signals/dossiers/run-daily" && c.method === "POST");
      expect(runCall).toBeTruthy();
    });
    await waitFor(() =>
      expect(screen.getByTestId("research-routines-notice").textContent).toMatch(/skipped_not_paired/),
    );
    const receiptsBox = await screen.findByTestId("research-source-receipts");
    expect(within(receiptsBox).getByText("mcp:leitro-research/list_notes")).toBeTruthy();
    expect(within(receiptsBox).getByText("collected")).toBeTruthy();
    expect(within(receiptsBox).getByText("3 items")).toBeTruthy();
  });

  it("surfaces markdown fetch errors visibly and fails closed on mismatched ADR-044 action card tiers", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/signals/blueprints/templates") return jsonResp({ templates: [] });
      if (path === "/api/signals/blueprints") return jsonResp({ instances: [] });
      if (path === "/api/signals/dossiers") {
        return jsonResp({
          dossiers: [
            {
              dossier_id: "dossier-2026-12-22-failclosed12",
              dossier_date: "2026-12-22",
              title: "Fail-Closed Governance Dossier",
              generated_at: "2026-12-22T08:15:00Z",
              push_summary: "Testing fail-closed gating.",
              sections: [],
              action_cards: [
                {
                  card_id: "card_mismatched_tier",
                  kind: DossierActionCardKind.LocalUnsentDraft,
                  risk_tier: DossierActionCardRiskTier.ExactDigestApproval,
                  title: "Mismatched local draft card",
                  summary: "Must not allow one-click local draft.",
                  delivery_policy: "exact_digest_approval",
                  requires_exact_digest_approval: false,
                  source_ref: "test",
                },
                {
                  card_id: "card_unknown_kind",
                  kind: "unknown_future_kind",
                  risk_tier: DossierActionCardRiskTier.SessionLowRisk,
                  title: "Unknown future action",
                  summary: "Must fail closed.",
                  delivery_policy: "session_low_risk_draft",
                  requires_exact_digest_approval: false,
                  source_ref: "test",
                },
              ],
              blueprint_receipt_count: 0,
              inbox_capture_count: 0,
              changed_signal_count: 0,
              synthesizer_invoked: false,
            },
          ],
        });
      }
      if (path === "/api/signals/dossiers/dossier-2026-12-22-failclosed12/markdown") {
        return jsonResp({ detail: { code: "dossier_markdown_corrupt", message: "Corrupt markdown" } }, 500);
      }
      return jsonResp({}, 404);
    });

    render(<ResearchRoutinesPanel bridge={makeBridge({ apiFetch })} />);

    await waitFor(() => expect(screen.getByTestId("dossier-markdown-error")).toBeTruthy());
    expect(screen.getByTestId("dossier-markdown-error").textContent).toMatch(/showing structured summary/i);

    // Both mismatched-tier and unknown-kind cards must fail closed with zero buttons
    for (const cardId of ["card_mismatched_tier", "card_unknown_kind"]) {
      const cardEl = screen.getByTestId(`dossier-action-card-${cardId}`);
      expect(within(cardEl).getByText("Needs your approval")).toBeTruthy();
      expect(within(cardEl).queryAllByRole("button")).toHaveLength(0);
      expect(within(cardEl).getByTestId(`card-governance-note-${cardId}`).textContent).toMatch(
        /exact-digest operator approval required/i,
      );
    }
  });

  it("applies px-form-row/px-select/px-input classes and renders inline bold/code markdown safely", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/signals/blueprints/templates") {
        return jsonResp({
          templates: [
            {
              template_id: "blueprint.research.feed.v1",
              version: "1.0.0",
              name: "Feed Monitor",
              description: "Monitors a topic feed.",
              signal_adapter: "feed",
              delivery_policy: "session_low_risk_draft",
              input_slots: [{ name: "topic", input_type: "string", description: "Topic keyword", required: true }],
            },
          ],
        });
      }
      if (path === "/api/signals/blueprints") return jsonResp({ instances: [] });
      if (path === "/api/signals/dossiers") {
        return jsonResp({
          dossiers: [
            {
              dossier_id: "dossier-2026-12-24-inline123",
              dossier_date: "2026-12-24",
              title: "Inline Markdown Dossier",
              generated_at: "2026-12-24T08:00:00Z",
              push_summary: "Inline test.",
              sections: [],
              action_cards: [],
              blueprint_receipt_count: 1,
              inbox_capture_count: 0,
              changed_signal_count: 1,
              synthesizer_invoked: false,
            },
          ],
        });
      }
      if (path === "/api/signals/dossiers/dossier-2026-12-24-inline123/markdown") {
        return jsonResp({
          dossier_id: "dossier-2026-12-24-inline123",
          markdown:
            "- **Dossier ID**: `dossier-2026-12-24-inline123`\nParagraph with **bold**, `inline_code`, **<img src=x onerror=alert(1)>**, and `<script>alert(1)</script>`.",
        });
      }
      return jsonResp({}, 404);
    });

    const { container } = render(<ResearchRoutinesPanel bridge={makeBridge({ apiFetch })} />);

    const templateSelect = await screen.findByLabelText("Blueprint template");
    expect(templateSelect.className).toContain("px-select");
    expect(templateSelect.closest("label")?.className).toContain("px-form-row");

    const instanceInput = screen.getByLabelText("Blueprint instance name");
    expect(instanceInput.className).toContain("px-input");
    expect(instanceInput.closest("label")?.className).toContain("px-form-row");

    const slotInput = screen.getByLabelText("Blueprint input topic");
    expect(slotInput.className).toContain("px-input");
    expect(slotInput.closest("label")?.className).toContain("px-form-row");

    await waitFor(() => {
      const blocks = screen.getByTestId("dossier-markdown-blocks");
      expect(blocks.textContent).toContain("Dossier ID");
      expect(blocks.textContent).not.toContain("**Dossier ID**");
      expect(blocks.textContent).not.toContain("`dossier-2026-12-24-inline123`");
      const strongs = Array.from(blocks.querySelectorAll("strong")).map((el) => el.textContent);
      const codes = Array.from(blocks.querySelectorAll("code")).map((el) => el.textContent);
      expect(strongs).toContain("Dossier ID");
      expect(strongs).toContain("bold");
      expect(strongs).toContain("<img src=x onerror=alert(1)>");
      expect(codes).toContain("dossier-2026-12-24-inline123");
      expect(codes).toContain("inline_code");
      expect(codes).toContain("<script>alert(1)</script>");
      expect(container.querySelector("img")).toBeNull();
      expect(container.querySelector("script")).toBeNull();
    });
  });

  it("renders ProactiveReadinessCard with honest badges, 1-click settings navigation, and Run Dossier Now", async () => {
    const onOpenSettings = vi.fn();
    let runDailyCalls = 0;
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/proactive-research/readiness") {
        return jsonResp({
          overall_status: ProactiveReadinessState.NeedsSetup,
          paired_edge_nodes: {
            status: ProactiveReadinessState.Offline,
            paired_node_count: 1,
            online_node_count: 0,
            browser_relay_ready: false,
            detail: "1 paired edge node(s), none currently online.",
            target_section: "devices",
            focus_target: null,
          },
          browser_companion_pack: {
            pack_id: "seraph.browser-companion-pack",
            display_name: "Browser Companion Pack (dsh-browser-agent)",
            status: ProactiveReadinessState.NeedsSetup,
            catalog_available: true,
            installed: false,
            enabled: false,
            detail: "Available in catalog; install from Extensions to enable browser relay.",
            target_section: "extensions",
            focus_target: "pack:seraph.browser-companion-pack",
          },
          connectors: [
            {
              id: "github",
              label: "GitHub",
              status: ProactiveReadinessState.Ready,
              detail: "Connected and ready.",
              target_section: "connectors",
              focus_target: "github",
            },
            {
              id: "gmail",
              label: "Gmail",
              status: ProactiveReadinessState.Offline,
              detail: "Connection needs reconnect.",
              target_section: "connectors",
              focus_target: "gmail",
            },
            {
              id: "google_calendar",
              label: "Google Calendar",
              status: ProactiveReadinessState.NeedsSetup,
              detail: "Not connected yet.",
              target_section: "connectors",
              focus_target: "google_calendar",
            },
            {
              id: "telegram",
              label: "Telegram",
              status: ProactiveReadinessState.NeedsSetup,
              detail: "Not paired yet.",
              target_section: "connectors",
              focus_target: "telegram",
            },
          ],
          daily_loop: {
            status: ProactiveReadinessState.Ready,
            configured_instance_count: 1,
            enabled_instance_count: 1,
            dossier_scheduler_ready: true,
            morning_briefing_scheduler_ready: true,
            last_dossier_at: "2026-12-26T08:15:00Z",
            last_dossier_date: "2026-12-26",
            detail: "1 enabled blueprint(s); daily dossier scheduler active.",
          },
        });
      }
      if (path === "/api/signals/dossiers/run-daily" && (init?.method ?? "GET") === "POST") {
        runDailyCalls += 1;
        return jsonResp({
          dossier: {
            dossier_id: "dossier-2026-12-26-live1",
            dossier_date: "2026-12-26",
            title: "Daily Work & Research Dossier (2026-12-26)",
            generated_at: "2026-12-26T09:00:00Z",
            push_summary: "Deterministic dossier run.",
            sections: [],
            action_cards: [],
            blueprint_receipt_count: 1,
            inbox_capture_count: 0,
            changed_signal_count: 0,
            synthesizer_invoked: false,
          },
          markdown: "# Daily Work & Research Dossier",
          telegram: {
            status: "skipped_unconfigured",
            dossier_date: "2026-12-26",
            dossier_id: "dossier-2026-12-26-live1",
            idempotency_key: "research-dossier-daily:2026-12-26",
          },
        });
      }
      if (path === "/api/signals/blueprints/templates") return jsonResp({ templates: [] });
      if (path === "/api/signals/blueprints") return jsonResp({ instances: [] });
      if (path === "/api/signals/dossiers") return jsonResp({ dossiers: [] });
      return jsonResp({}, 404);
    });

    render(
      <ResearchRoutinesPanel
        bridge={makeBridge({ apiFetch })}
        onOpenSettings={onOpenSettings}
      />,
    );

    const card = await screen.findByTestId("proactive-readiness-card");
    const edgeRow = await within(card).findByTestId("readiness-row-edge-nodes");
    expect(edgeRow.textContent).toContain("OFFLINE");
    fireEvent.click(within(edgeRow).getByRole("button", { name: /Open Devices/i }));
    expect(onOpenSettings).toHaveBeenCalledWith(SettingsSection.Devices, undefined);

    const packRow = within(card).getByTestId("readiness-row-browser-pack");
    expect(packRow.textContent).toContain("NEEDS SETUP");
    fireEvent.click(within(packRow).getByRole("button", { name: /Open Extensions/i }));
    expect(onOpenSettings).toHaveBeenCalledWith(
      SettingsSection.Extensions,
      "pack:seraph.browser-companion-pack",
    );

    const githubRow = within(card).getByTestId("readiness-connector-github");
    expect(githubRow.textContent).toContain("READY");
    expect(within(githubRow).queryByRole("button", { name: /Connect/i })).toBeNull();

    const gmailRow = within(card).getByTestId("readiness-connector-gmail");
    expect(gmailRow.textContent).toContain("OFFLINE");
    fireEvent.click(within(gmailRow).getByRole("button", { name: /Connect/i }));
    expect(onOpenSettings).toHaveBeenCalledWith(SettingsSection.Connectors, "gmail");

    const loopRow = within(card).getByTestId("readiness-row-daily-loop");
    expect(loopRow.textContent).toContain("READY");
    expect(loopRow.textContent).toContain("Last dossier: 2026-12-26");
    fireEvent.click(within(loopRow).getByRole("button", { name: /Run Dossier Now/i }));

    await waitFor(() => {
      expect(runDailyCalls).toBe(1);
    });
  });

  it("fails closed on malformed readiness payload, mobile lock, and aborts in-flight fetch on unmount", async () => {
    expect(parseProactiveReadinessPayload(null)).toBeNull();
    expect(parseProactiveReadinessPayload({ overall_status: "bogus" })).toBeNull();

    // 1. Mobile pairing active -> fails closed, never calls readiness endpoint
    const mobileFetch = vi.fn(async (path: string) => {
      if (path === "/api/signals/blueprints/templates") return jsonResp({ templates: [] });
      if (path === "/api/signals/blueprints") return jsonResp({ instances: [] });
      if (path === "/api/signals/dossiers") return jsonResp({ dossiers: [] });
      return jsonResp({}, 404);
    });
    const mobileRender = render(
      <ResearchRoutinesPanel
        bridge={makeBridge({
          apiFetch: mobileFetch,
          getMobilePairingStatus: vi.fn(async () => ({
            configured: true,
            origin: "https://seraph.local",
            pairing_id_prefix: "pair-1",
          })),
        })}
      />,
    );
    await screen.findByTestId("proactive-readiness-mobile-locked");
    expect(
      mobileFetch.mock.calls.some(([p]) => p === "/api/proactive-research/readiness"),
    ).toBe(false);
    mobileRender.unmount();

    // 2. Unmount aborts in-flight readiness request cleanly
    let readinessSignal: AbortSignal | undefined;
    const abortableFetch = vi.fn((path: string, init?: RequestInit) => {
      if (path === "/api/proactive-research/readiness") {
        readinessSignal = init?.signal ?? undefined;
        return new Promise<Response>(() => {
          // Never resolves; expects abort on unmount.
        });
      }
      return Promise.resolve(jsonResp({}, 404));
    });
    const pendingRender = render(
      <ResearchRoutinesPanel bridge={makeBridge({ apiFetch: abortableFetch })} />,
    );
    await waitFor(() => {
      expect(readinessSignal).toBeDefined();
    });
    expect(readinessSignal?.aborted).toBe(false);
    pendingRender.unmount();
    expect(readinessSignal?.aborted).toBe(true);
  });

  it("preserves this binding on class bridge.openSettings, resets on unlocked->locked bridge swap, and surfaces 404 notice", async () => {
    // 1. Class-based bridge whose openSettings depends on `this`
    class ClassBridge {
      readonly opened: Array<{ section?: SettingsSection; focusTarget?: string }> = [];
      readonly base: SeraphHostBridge;

      constructor(apiFetch: SeraphHostBridge["apiFetch"]) {
        this.base = makeBridge({ apiFetch });
      }

      openSettings(section?: SettingsSection, focusTarget?: string): void {
        this.opened.push({ section, focusTarget });
      }

      asHostBridge(): SeraphHostBridge {
        const self = this;
        return {
          ...this.base,
          openSettings: self.openSettings,
          // Attach the receiver property directly on the object so calling as `bridge.openSettings(...)`
          // requires preserved receiver binding (`this === bridge`).
          opened: this.opened,
        } as SeraphHostBridge & { opened: typeof self.opened };
      }
    }

    const readinessPayload = {
      overall_status: ProactiveReadinessState.NeedsSetup,
      paired_edge_nodes: {
        status: ProactiveReadinessState.NeedsSetup,
        paired_node_count: 0,
        online_node_count: 0,
        browser_relay_ready: false,
        detail: "No paired Mac or desktop edge node yet.",
        target_section: "devices",
        focus_target: null,
      },
      browser_companion_pack: {
        pack_id: "seraph.browser-companion-pack",
        display_name: "Browser Companion Pack (dsh-browser-agent)",
        status: ProactiveReadinessState.NeedsSetup,
        catalog_available: true,
        installed: false,
        enabled: false,
        detail: "Available in catalog.",
        target_section: "extensions",
        focus_target: "pack:seraph.browser-companion-pack",
      },
      connectors: [],
      daily_loop: {
        status: ProactiveReadinessState.NeedsSetup,
        configured_instance_count: 0,
        enabled_instance_count: 0,
        dossier_scheduler_ready: false,
        morning_briefing_scheduler_ready: false,
        last_dossier_at: null,
        last_dossier_date: null,
        detail: "No research blueprints configured yet.",
      },
    };

    const classInstance = new ClassBridge(
      vi.fn(async (path: string) => {
        if (path === "/api/proactive-research/readiness") return jsonResp(readinessPayload);
        return jsonResp({}, 404);
      }),
    );
    const unlockedBridge = classInstance.asHostBridge();

    const { rerender } = render(<ResearchRoutinesPanel bridge={unlockedBridge} />);
    const card = await screen.findByTestId("proactive-readiness-card");
    const edgeRow = await within(card).findByTestId("readiness-row-edge-nodes");
    fireEvent.click(within(edgeRow).getByRole("button", { name: /Open Devices/i }));
    expect(classInstance.opened).toEqual([{ section: SettingsSection.Devices, focusTarget: undefined }]);

    // 2. Swap to a mobile-locked bridge -> resets mobileLocked/readiness and fails closed
    const lockedFetch = vi.fn(async (_path: string) => jsonResp({}, 404));
    const lockedBridge = makeBridge({
      apiFetch: lockedFetch,
      getMobilePairingStatus: vi.fn(async () => ({
        configured: true,
        origin: "https://seraph.local",
        pairing_id_prefix: "pair-2",
      })),
    });
    rerender(<ResearchRoutinesPanel bridge={lockedBridge} />);
    await screen.findByTestId("proactive-readiness-mobile-locked");
    expect(screen.queryByTestId("proactive-readiness-card")).toBeNull();
    expect(
      lockedFetch.mock.calls.some(([p]) => p === "/api/proactive-research/readiness"),
    ).toBe(false);

    // 3. HTTP 404 surfaces explicit unavailable notice instead of blank card
    const notFoundBridge = makeBridge({
      apiFetch: vi.fn(async () => jsonResp({}, 404)),
    });
    rerender(<ResearchRoutinesPanel bridge={notFoundBridge} />);
    const errEl = await screen.findByTestId("proactive-readiness-error");
    expect(errEl.textContent).toContain("unavailable");
  });
});
