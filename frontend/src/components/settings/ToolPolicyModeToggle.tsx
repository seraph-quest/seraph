import { useChatStore } from "../../stores/chatStore";
import { PolicyModeToggle, type PolicyModeOption } from "./PolicyModeToggle";

type ToolPolicyMode = "safe" | "balanced" | "full";

const MODES: PolicyModeOption<ToolPolicyMode>[] = [
  { value: "safe", label: "Safe", desc: "Read-focused tools only" },
  { value: "balanced", label: "Balanced", desc: "Allow edits, block high-risk tools" },
  { value: "full", label: "Full", desc: "All tools, including shell commands and the vault" },
];

export function ToolPolicyModeToggle() {
  return (
    <PolicyModeToggle<ToolPolicyMode>
      endpoint="/api/settings/tool-policy-mode"
      modes={MODES}
      defaultMode="full"
      title="Tool Policy"
      onSaved={() => useChatStore.getState().fetchToolRegistry()}
    />
  );
}