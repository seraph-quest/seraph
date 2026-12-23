import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { AddCapabilityWizard, CapabilityTemplateId } from "./AddCapabilityWizard";
import {
  MeshNodeKind,
  MeshNodeStatus,
  MeshPlatform,
  NodeCapabilityKind,
  NodeCapabilityRiskTier,
  NodeCapabilitySetupAction,
  NodeCapabilityState,
  SettingsSection,
  type DeviceMeshSnapshot,
} from "../types";
import type { SeraphHostBridge } from "../runtime/hostBridge";

const SAMPLE_MESH: DeviceMeshSnapshot = {
  generated_at: "2026-12-23T19:00:00Z",
  online_count: 2,
  total_count: 3,
  nodes: [
    {
      node_id: "core-host",
      label: "jupyter",
      kind: MeshNodeKind.CoreHost,
      platform: MeshPlatform.Linux,
      status: MeshNodeStatus.Online,
      paired: true,
      revoked: false,
      can_dispatch: true,
      can_revoke: false,
      action_authority: true,
      capabilities: ["chat", "mcp.core"],
      mcp_servers: ["github"],
      typed_capabilities: [
        {
          id: "cli:github",
          kind: NodeCapabilityKind.Cli,
          target_node_id: "core-host",
          display_name: "GitHub CLI (gh)",
          state: NodeCapabilityState.NeedsAuth,
          risk_tier: NodeCapabilityRiskTier.ReadOnly,
          auth_hint: "Run 'gh auth login' on jupyter",
          setup_action: NodeCapabilitySetupAction.CheckOnNode,
          tools: ["github_repo_summary"],
          checked_at: "2026-12-23T19:00:00Z",
        },
      ],
      last_seen_at: "2026-12-23T19:00:00Z",
      degraded_state: null,
      spool_count: 0,
      spool_bytes: 0,
      extension_id: null,
      reference: null,
      pairing_id: null,
    },
    {
      node_id: "mac-work-1",
      label: "Work MacBook",
      kind: MeshNodeKind.DesktopDaemon,
      platform: MeshPlatform.Macos,
      status: MeshNodeStatus.Online,
      paired: true,
      revoked: false,
      can_dispatch: true,
      can_revoke: true,
      action_authority: true,
      capabilities: ["media.ingest", "desktop_control"],
      mcp_servers: ["apple-edge"],
      typed_capabilities: [
        {
          id: "mcp:apple-edge",
          kind: NodeCapabilityKind.McpServer,
          target_node_id: "mac-work-1",
          display_name: "apple-edge",
          state: NodeCapabilityState.Ready,
          risk_tier: NodeCapabilityRiskTier.ApprovalRequired,
          auth_hint: null,
          setup_action: null,
          tools: ["reminders_list"],
          checked_at: "2026-12-23T19:00:00Z",
        },
      ],
      last_seen_at: "2026-12-23T18:59:55Z",
      degraded_state: null,
      spool_count: 0,
      spool_bytes: 0,
      extension_id: "seraph.openclaw-local-bridge",
      reference: "node_adapters/openclaw-device.yaml",
      pairing_id: "pair-1",
    },
    {
      node_id: "phone:pair-ios-1",
      label: "Pawel iPhone",
      kind: MeshNodeKind.CoachPhone,
      platform: MeshPlatform.Ios,
      status: MeshNodeStatus.Offline,
      paired: true,
      revoked: false,
      can_dispatch: false,
      can_revoke: true,
      action_authority: false,
      capabilities: ["coach.use", "voice.chat"],
      mcp_servers: [],
      typed_capabilities: [],
      last_seen_at: null,
      degraded_state: null,
      spool_count: 0,
      spool_bytes: 0,
      extension_id: null,
      reference: null,
      pairing_id: "pair-ios-1",
    },
  ],
};

function makeBridge(apiFetchImpl?: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
  const apiFetch: SeraphHostBridge["apiFetch"] =
    apiFetchImpl ??
    vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/nodes/mesh") {
        return new Response(JSON.stringify(SAMPLE_MESH), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (path === "/api/nodes/mesh/mac-work-1/probe" && init?.method === "POST") {
        return new Response(
          JSON.stringify({
            node_id: "mac-work-1",
            label: "Work MacBook",
            kind: MeshNodeKind.DesktopDaemon,
            status: MeshNodeStatus.Online,
            probed_at: "2026-12-23T19:00:10Z",
            bridge_reachable: true,
            edge_mcp_servers: ["apple-edge"],
            mcp_servers: ["apple-edge"],
            capabilities: ["media.ingest"],
            typed_capabilities: SAMPLE_MESH.nodes[1].typed_capabilities,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ detail: "not found" }), { status: 404 });
    });

  return {
    apiFetch,
  } as unknown as SeraphHostBridge;
}

describe("AddCapabilityWizard", () => {
  it("walks all 4 steps for Core GitHub CLI with host-qualified ssh command and live readback", async () => {
    const bridge = makeBridge();
    const onClose = vi.fn();
    const onCompleted = vi.fn();

    render(
      <AddCapabilityWizard
        bridge={bridge}
        open={true}
        onClose={onClose}
        onCompleted={onCompleted}
      />,
    );

    // Step 1: Choose Machine shows live nodes including jupyter (core-host) and Work MacBook
    await waitFor(() => {
      expect(screen.getByTestId("wizard-node-core-host")).toBeTruthy();
      expect(screen.getByTestId("wizard-node-mac-work-1")).toBeTruthy();
    });
    expect(screen.getByTestId("wizard-node-core-host").textContent).toContain("jupyter");

    fireEvent.click(screen.getByTestId("wizard-next"));

    // Step 2: Choose Capability shows templates with Desktop Control disabled for core_host
    expect(screen.getByTestId("wizard-step-capability")).toBeTruthy();
    const desktopBtn = screen.getByTestId(`wizard-template-${CapabilityTemplateId.DesktopControl}`) as HTMLButtonElement;
    expect(desktopBtn.disabled).toBe(true);

    fireEvent.click(screen.getByTestId(`wizard-template-${CapabilityTemplateId.GithubCli}`));
    fireEvent.click(screen.getByTestId("wizard-next"));

    // Step 3: Guided Setup displays host-qualified `ssh jupyter gh auth login`
    expect(screen.getByTestId("wizard-ssh-command").textContent).toBe("ssh jupyter gh auth login");
    fireEvent.click(screen.getByTestId("wizard-next"));

    // Step 4: Live Status Readback refreshes GET /api/nodes/mesh and shows needs_auth + auth_hint
    await waitFor(() => {
      expect(screen.getByTestId("wizard-readback-cap-cli:github")).toBeTruthy();
    });
    expect(screen.getByTestId("wizard-readback-cap-cli:github").textContent).toContain("needs_auth");
    expect(screen.getByTestId("wizard-readback-cap-cli:github").textContent).toContain("Run 'gh auth login' on jupyter");

    fireEvent.click(screen.getByTestId("wizard-done"));
    expect(onCompleted).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("probes Edge node via POST /api/nodes/mesh/{node_id}/probe and shows Browser Companion governance disclosure", async () => {
    const bridge = makeBridge();
    render(<AddCapabilityWizard bridge={bridge} open={true} onClose={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByTestId("wizard-node-mac-work-1")).toBeTruthy();
    });

    // Pick Desktop Daemon node
    fireEvent.click(screen.getByTestId("wizard-node-mac-work-1"));
    fireEvent.click(screen.getByTestId("wizard-next"));

    // Pick Browser Companion (dsh-browser-agent)
    fireEvent.click(screen.getByTestId(`wizard-template-${CapabilityTemplateId.BrowserCompanion}`));
    fireEvent.click(screen.getByTestId("wizard-next"));

    // Step 3: Governance disclosure + Probe Node Now
    const disclosure = screen.getByTestId("wizard-browser-disclosure");
    expect(disclosure.textContent).toContain("Dedicated Profile");
    expect(disclosure.textContent).toContain("site_policy");
    expect(disclosure.textContent).toContain("exact SHA-256 digest");

    fireEvent.click(screen.getByTestId("wizard-probe-node"));
    await waitFor(() => {
      expect(screen.getByTestId("wizard-probe-result")).toBeTruthy();
    });
    expect(screen.getByTestId("wizard-probe-result").textContent).toContain("Reachable");
    expect(screen.getByTestId("wizard-probe-result").textContent).toContain("apple-edge");
  });

  it("deep-links OAuth templates to Connectors settings", async () => {
    const bridge = makeBridge();
    const onOpenSettings = vi.fn();
    const onClose = vi.fn();

    render(
      <AddCapabilityWizard
        bridge={bridge}
        open={true}
        onClose={onClose}
        onOpenSettings={onOpenSettings}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("wizard-node-core-host")).toBeTruthy();
    });
    fireEvent.click(screen.getByTestId("wizard-next"));
    fireEvent.click(screen.getByTestId(`wizard-template-${CapabilityTemplateId.GmailCalendar}`));
    fireEvent.click(screen.getByTestId("wizard-next"));

    fireEvent.click(screen.getByTestId("wizard-open-connectors"));
    expect(onOpenSettings).toHaveBeenCalledWith(SettingsSection.Integrations);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("renders nothing and makes zero fetches when mobileLocked is not false", () => {
    const apiFetch = vi.fn();
    const bridge = makeBridge(apiFetch);
    const { container } = render(
      <AddCapabilityWizard
        bridge={bridge}
        open={true}
        mobileLocked={true}
        onClose={vi.fn()}
      />,
    );
    expect(container.innerHTML).toBe("");
    expect(apiFetch).not.toHaveBeenCalled();
  });
});
