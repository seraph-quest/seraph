import { PolicyModeToggle, type PolicyModeOption } from "./PolicyModeToggle";

type ApprovalMode = "off" | "high_risk";

const MODES: PolicyModeOption<ApprovalMode>[] = [
  { value: "high_risk", label: "High Risk", desc: "Approve shell, secret, and MCP actions" },
  { value: "off", label: "Off", desc: "Run risky tools without confirmation" },
];

export function ApprovalModeToggle() {
  return (
    <PolicyModeToggle<ApprovalMode>
      endpoint="/api/settings/approval-mode"
      modes={MODES}
      defaultMode="high_risk"
      title="High-Risk Approval"
    />
  );
}