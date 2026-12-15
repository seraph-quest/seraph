// Capability action type allowlists shared by the cockpit and its surfaces (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import type { CapabilityAction } from "./cockpitViewTypes";
export const SUPPORTED_CAPABILITY_ACTION_TYPES = new Set<CapabilityAction["type"]>([
  "enable_extension",
  "toggle_skill",
  "toggle_workflow",
  "toggle_mcp_server",
  "test_mcp_server",
  "test_native_notification",
  "set_tool_policy",
  "set_mcp_policy",
  "install_catalog_item",
  "activate_starter_pack",
  "open_settings",
]);

export const LOW_RISK_BATCH_CAPABILITY_ACTION_TYPES = new Set<CapabilityAction["type"]>([
  "toggle_skill",
  "toggle_workflow",
  "test_mcp_server",
  "test_native_notification",
  "open_settings",
]);

export function isLowRiskBatchCapabilityAction(action: CapabilityAction): boolean {
  return LOW_RISK_BATCH_CAPABILITY_ACTION_TYPES.has(action.type);
}
