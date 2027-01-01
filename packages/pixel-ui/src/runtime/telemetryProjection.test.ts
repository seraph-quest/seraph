import { describe, expect, it } from "vitest";
import { InputLaneState } from "../components/DesktopControlLaneCard";
import type { ChatSnapshot } from "../runtime/hostBridge";
import {
  buildRuntimeTelemetryProjection,
  SystemNodeKind,
  SystemNodeStatus,
} from "./telemetryProjection";
import {
  CompanionState,
  DedicatedBrowserProfileState,
  MeshNodeStatus,
  MessageKind,
  ReviewedConnectionState,
  ThemeMode,
} from "../types";

function makeSnapshot(overrides: Partial<ChatSnapshot> = {}): ChatSnapshot {
  return {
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
    ...overrides,
  };
}

describe("buildRuntimeTelemetryProjection", () => {
  it("handles completely empty input safely and always emits SeraphCore center", () => {
    const projection = buildRuntimeTelemetryProjection({});
    expect(projection.center.id).toBe("seraph-core");
    expect(projection.center.kind).toBe(SystemNodeKind.SeraphCore);
    expect(projection.center.status).toBe(SystemNodeStatus.Ready);
    expect(projection.nodes).toEqual([]);
    expect(projection.edges).toEqual([]);
    expect(projection.activityLabel).toBe("Ready");
    expect(projection.activeCount).toBe(0);
    expect(projection.attentionCount).toBe(0);
    expect(projection.offlineCount).toBe(0);
  });

  it("emits every SystemNodeKind and SystemNodeStatus from real backend schemas", () => {
    const projection = buildRuntimeTelemetryProjection({
      snapshot: makeSnapshot({
        busy: true,
        messages: [
          {
            id: "tool-1",
            kind: MessageKind.Tool,
            content: "not used for status prose",
            timestamp: 100,
            toolCard: {
              id: "tc-1",
              toolName: "web_search",
              summary: "Searching",
              status: "running",
            },
          },
        ],
      }),
      runtimeStatusPayload: {
        effective_runtime: {
          active_provider_policy: "near_ai_only",
          configured_profile: "near_ai.text",
          model_label: "Seraph TEE Text",
          configured_model: "near/text-model",
          inference_ready: true,
          inference_readiness: {
            status: "ready",
            reasons: [],
          },
        },
      },
      nodes: [
        {
          node_id: "mac-1",
          label: "Work Mac",
          kind: "desktop_daemon",
          platform: "macos",
          status: MeshNodeStatus.Online,
          capabilities: ["media.ingest"],
        },
        {
          node_id: "phone-1",
          label: "iPhone",
          platform: "ios",
          status: MeshNodeStatus.Offline,
        },
        {
          node_id: "node-degraded",
          label: "Linux Box",
          platform: "linux",
          status: MeshNodeStatus.Online,
          degraded_state: "capture_paused",
          spool_count: 3,
        },
      ],
      mcpServers: {
        github: {
          enabled: true,
          connected: true,
          tool_count: 12,
          managed_by_mcp_host: true,
        },
        disabled_srv: {
          enabled: false,
          connected: false,
        },
      },
      connectors: [
        {
          connector_id: "mail",
          display_name: "Mail",
          enabled: true,
          available: true,
          connections: [{ state: ReviewedConnectionState.NeedsReconnect }],
        },
      ],
      browserLane: {
        configured: true,
        state: DedicatedBrowserProfileState.Active,
        profile_slug: "operator-browser",
        active_session_id: "bs-1",
        allowed_origins: ["https://example.org"],
      },
      desktopLane: {
        enabled: true,
        lane_state: InputLaneState.Idle,
        adapter_available: true,
        grants: [],
        recent_ledger_count: 0,
        in_doubt_count: 0,
      },
      memoryFactCount: 42,
    });

    const kinds = new Set([projection.center.kind, ...projection.nodes.map((n) => n.kind)]);
    expect(kinds).toEqual(
      new Set([
        SystemNodeKind.SeraphCore,
        SystemNodeKind.ModelRoute,
        SystemNodeKind.DeviceNode,
        SystemNodeKind.McpServer,
        SystemNodeKind.Connector,
        SystemNodeKind.BrowserLane,
        SystemNodeKind.DesktopLane,
        SystemNodeKind.MemoryStore,
      ]),
    );

    const statuses = new Set([projection.center.status, ...projection.nodes.map((n) => n.status)]);
    expect(statuses).toEqual(
      new Set([
        SystemNodeStatus.Active,
        SystemNodeStatus.Ready,
        SystemNodeStatus.Attention,
        SystemNodeStatus.Offline,
      ]),
    );

    expect(projection.center.status).toBe(SystemNodeStatus.Active);
    expect(projection.activityLabel).toBe("Running Search the web");

    const modelNode = projection.nodes.find((n) => n.id === "model-route");
    expect(modelNode?.status).toBe(SystemNodeStatus.Active);
    expect(modelNode?.meta?.Model).toBe("Seraph TEE Text");
    expect(modelNode?.meta?.Profile).toBe("near_ai.text");
    expect(modelNode?.meta?.Policy).toBe("Private Cloud (NEAR AI)");

    expect(projection.edges).toHaveLength(projection.nodes.length);
    for (const edge of projection.edges) {
      expect(edge.fromId).toBe(projection.center.id);
      const target = projection.nodes.find((n) => n.id === edge.toId);
      expect(target).toBeDefined();
      expect(edge.status).toBe(target?.status);
      expect(edge.active).toBe(target?.status === SystemNodeStatus.Active);
    }

    const memoryNode = projection.nodes.find((n) => n.kind === SystemNodeKind.MemoryStore);
    expect(memoryNode?.count).toBe(42);
    expect(memoryNode?.summary).toBe("42 saved records");

    expect(projection.activeCount).toBe(3); // center + model-route + browser-lane
    expect(projection.attentionCount).toBe(2); // node-degraded + connector:mail
    expect(projection.offlineCount).toBe(1); // phone-1
  });

  it("maps DesktopControlStatusPayload states accurately and fails closed on empty payload", () => {
    const emptyDesktop = buildRuntimeTelemetryProjection({ desktopLane: {} });
    expect(emptyDesktop.nodes.find((n) => n.id === "desktop-lane")?.status).toBe(
      SystemNodeStatus.Offline,
    );
    expect(emptyDesktop.nodes.find((n) => n.id === "desktop-lane")?.summary).toBe(
      "Status unavailable",
    );

    const revokedDesktop = buildRuntimeTelemetryProjection({
      desktopLane: {
        enabled: true,
        lane_state: InputLaneState.Revoked,
        adapter_available: true,
        grants: [],
        recent_ledger_count: 2,
      },
    });
    expect(revokedDesktop.nodes.find((n) => n.id === "desktop-lane")?.status).toBe(
      SystemNodeStatus.Attention,
    );

    const inDoubtDesktop = buildRuntimeTelemetryProjection({
      desktopLane: {
        enabled: true,
        lane_state: InputLaneState.Idle,
        adapter_available: true,
        grants: [],
        recent_ledger_count: 5,
        in_doubt_count: 2,
      },
    });
    const inDoubtNode = inDoubtDesktop.nodes.find((n) => n.id === "desktop-lane");
    expect(inDoubtNode?.status).toBe(SystemNodeStatus.Attention);
    expect(inDoubtNode?.summary).toBe("2 actions in doubt");
    expect(inDoubtNode?.count).toBe(2);

    const heldDesktop = buildRuntimeTelemetryProjection({
      desktopLane: {
        enabled: true,
        lane_state: InputLaneState.Held,
        active_holder: "turn-42",
        adapter_available: true,
        grants: [{ app_id: "com.apple.Terminal", allowed_actions: ["focus"] }],
        recent_ledger_count: 1,
      },
    });
    const heldNode = heldDesktop.nodes.find((n) => n.id === "desktop-lane");
    expect(heldNode?.status).toBe(SystemNodeStatus.Active);
    expect(heldNode?.summary).toBe("Held by turn-42");

    const unavailableDesktop = buildRuntimeTelemetryProjection({
      desktopLane: {
        enabled: true,
        lane_state: InputLaneState.Idle,
        adapter_available: false,
        grants: [],
        recent_ledger_count: 0,
      },
    });
    expect(unavailableDesktop.nodes.find((n) => n.id === "desktop-lane")?.status).toBe(
      SystemNodeStatus.Offline,
    );

    const readyDesktop = buildRuntimeTelemetryProjection({
      desktopLane: {
        enabled: true,
        lane_state: InputLaneState.Idle,
        adapter_available: true,
        grants: [],
        recent_ledger_count: 0,
        in_doubt_count: 0,
      },
    });
    expect(readyDesktop.nodes.find((n) => n.id === "desktop-lane")?.status).toBe(
      SystemNodeStatus.Ready,
    );
  });

  it("escalates center to Attention on pending approvals, voiceError, and CompanionState.Alert", () => {
    const approvals = buildRuntimeTelemetryProjection({
      snapshot: makeSnapshot({ busy: true }),
      pendingApprovalsCount: 2,
    });
    expect(approvals.center.status).toBe(SystemNodeStatus.Attention);
    expect(approvals.activityLabel).toBe("2 approvals waiting");
    expect(approvals.center.count).toBe(2);
    expect(approvals.attentionCount).toBe(1);

    const voiceErr = buildRuntimeTelemetryProjection({
      snapshot: makeSnapshot({ voiceError: "Microphone permission denied" }),
    });
    expect(voiceErr.center.status).toBe(SystemNodeStatus.Attention);
    expect(voiceErr.activityLabel).toBe("Voice needs attention");

    const alertState = buildRuntimeTelemetryProjection({
      snapshot: makeSnapshot({ voiceState: CompanionState.Alert }),
    });
    expect(alertState.center.status).toBe(SystemNodeStatus.Attention);
    expect(alertState.activityLabel).toBe("Needs you");
  });

  it("marks center, model route, and memory store Offline when host is disconnected (even with stale inference_ready: false)", () => {
    const projection = buildRuntimeTelemetryProjection({
      snapshot: makeSnapshot({ connected: false, busy: true }),
      runtimeStatusPayload: {
        effective_runtime: {
          active_provider_policy: "own_server_only",
          inference_ready: false,
          inference_readiness: {
            status: "not_ready",
            reasons: ["no model configured"],
          },
        },
      },
      memoryFactCount: 7,
    });
    expect(projection.center.status).toBe(SystemNodeStatus.Offline);
    expect(projection.activityLabel).toBe("Disconnected");
    expect(projection.nodes.find((n) => n.kind === SystemNodeKind.ModelRoute)?.status).toBe(
      SystemNodeStatus.Offline,
    );
    expect(projection.nodes.find((n) => n.kind === SystemNodeKind.MemoryStore)?.status).toBe(
      SystemNodeStatus.Offline,
    );
    expect(projection.offlineCount).toBe(3);
  });

  it("fails closed for unknown device status, unknown MCP connected, and revoked-only connectors", () => {
    const projection = buildRuntimeTelemetryProjection({
      nodes: [{ node_id: "mystery", label: "Mystery Device" }],
      mcpServers: {
        unknown_mcp: { enabled: true },
        broken_mcp: { enabled: true, connected: false, error: "timeout" },
      },
      connectors: [
        {
          connector_id: "revoked-conn",
          display_name: "Revoked Conn",
          enabled: true,
          available: true,
          connections: [{ state: ReviewedConnectionState.Revoked }],
        },
        {
          connector_id: "unknown-conn",
          display_name: "Unknown Conn",
          enabled: true,
        },
      ],
      browserLane: {
        configured: true,
        state: DedicatedBrowserProfileState.Ready,
        kill_switch_active: true,
      },
    });

    expect(projection.nodes.find((n) => n.id === "device:mystery")?.status).toBe(
      SystemNodeStatus.Offline,
    );
    expect(projection.nodes.find((n) => n.id === "mcp:unknown_mcp")?.status).toBe(
      SystemNodeStatus.Offline,
    );
    expect(projection.nodes.find((n) => n.id === "mcp:broken_mcp")?.status).toBe(
      SystemNodeStatus.Attention,
    );
    expect(projection.nodes.find((n) => n.id === "connector:revoked-conn")?.status).toBe(
      SystemNodeStatus.Disabled,
    );
    expect(projection.nodes.find((n) => n.id === "connector:unknown-conn")?.status).toBe(
      SystemNodeStatus.Offline,
    );
    expect(projection.nodes.find((n) => n.id === "browser-lane")?.status).toBe(
      SystemNodeStatus.Attention,
    );
  });

  it("omits unconfigured/disabled optional connectors, MCP servers, browser and desktop lanes while keeping active/attention/offline nodes", () => {
    const projection = buildRuntimeTelemetryProjection({
      connectors: [
        {
          connector_id: "gmail",
          display_name: "Gmail",
          enabled: true,
          available: true,
          connections: [],
        },
        {
          connector_id: "slack",
          display_name: "Slack",
          enabled: false,
          available: true,
          connections: [],
        },
        {
          connector_id: "github",
          display_name: "GitHub",
          enabled: true,
          available: true,
          connections: [{ state: "active", account_label: "octocat" }],
        },
      ],
      mcpServers: {
        off_srv: { enabled: false, connected: false },
        down_srv: { enabled: true, connected: false },
      },
      browserLane: { configured: false, state: DedicatedBrowserProfileState.Disabled },
      desktopLane: { enabled: false, lane_state: InputLaneState.Idle, adapter_available: true },
    });

    expect(projection.nodes.find((n) => n.id === "connector:gmail")).toBeUndefined();
    expect(projection.nodes.find((n) => n.id === "connector:slack")).toBeUndefined();
    expect(projection.nodes.find((n) => n.id === "mcp:off_srv")).toBeUndefined();
    expect(projection.nodes.find((n) => n.id === "browser-lane")).toBeUndefined();
    expect(projection.nodes.find((n) => n.id === "desktop-lane")).toBeUndefined();

    const github = projection.nodes.find((n) => n.id === "connector:github");
    expect(github?.status).toBe(SystemNodeStatus.Active);
    expect(github?.summary).toBe("octocat");
    expect(projection.nodes.find((n) => n.id === "mcp:down_srv")?.status).toBe(SystemNodeStatus.Offline);
  });

  it("ignores chat prose and only uses structured ToolStreamCard running status", () => {
    const projection = buildRuntimeTelemetryProjection({
      snapshot: makeSnapshot({
        messages: [
          {
            id: "user-1",
            kind: MessageKind.User,
            content: "ERROR OFFLINE running tool_execute approval required!",
            timestamp: 1,
          },
          {
            id: "tool-done",
            kind: MessageKind.Tool,
            content: "completed",
            timestamp: 2,
            toolCard: {
              id: "tc-done",
              toolName: "shell_execute",
              summary: "Done",
              status: "done",
            },
          },
        ],
      }),
    });
    expect(projection.center.status).toBe(SystemNodeStatus.Ready);
    expect(projection.activityLabel).toBe("Ready");
  });

  it("tracks voice states Listening, Speaking, and Thinking as Active", () => {
    expect(
      buildRuntimeTelemetryProjection({
        snapshot: makeSnapshot({ voiceState: CompanionState.Listening }),
      }).activityLabel,
    ).toBe("Listening");
    expect(
      buildRuntimeTelemetryProjection({
        snapshot: makeSnapshot({ voiceState: CompanionState.Speaking }),
      }).activityLabel,
    ).toBe("Speaking");
    expect(
      buildRuntimeTelemetryProjection({
        snapshot: makeSnapshot({ voiceState: CompanionState.Thinking }),
      }).activityLabel,
    ).toBe("Thinking");
  });
});
