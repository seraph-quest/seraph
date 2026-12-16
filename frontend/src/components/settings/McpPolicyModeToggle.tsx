import { useChatStore } from "../../stores/chatStore";
import { PolicyModeToggle, type PolicyModeOption } from "./PolicyModeToggle";

type McpPolicyMode = "disabled" | "approval" | "full";

const MODES: PolicyModeOption<McpPolicyMode>[] = [
  { value: "disabled", label: "Disabled", desc: "Hide external MCP tools completely" },
  { value: "approval", label: "Ask First", desc: "Allow MCP tools, but approve every call" },
  { value: "full", label: "Full", desc: "Allow MCP tools; High-Risk Approval decides when to ask" },
];

export function McpPolicyModeToggle() {
  return (
    <PolicyModeToggle<McpPolicyMode>
      endpoint="/api/settings/mcp-policy-mode"
      modes={MODES}
      defaultMode="full"
      title="MCP Access"
      onSaved={() => useChatStore.getState().fetchToolRegistry()}
    />
  );
}