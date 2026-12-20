import { PolicyModeToggle, type PolicyModeOption } from "./PolicyModeToggle";

type Mode = "focus" | "balanced" | "active";

const MODES: PolicyModeOption<Mode>[] = [
  { value: "focus", label: "Focus", desc: "Only scheduled briefings" },
  { value: "balanced", label: "Balanced", desc: "Smart timing (default)" },
  { value: "active", label: "Active", desc: "Real-time coaching" },
];

export function InterruptionModeToggle() {
  return (
    <PolicyModeToggle<Mode>
      endpoint="/api/settings/interruption-mode"
      modes={MODES}
      defaultMode="balanced"
      title="Interruption Mode"
    />
  );
}