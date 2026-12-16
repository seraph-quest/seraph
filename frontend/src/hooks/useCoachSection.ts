// Coach cockpit section gating (#1475, #1516): moved out of CockpitView with the
// split. The Coach section is offered only while the runtime reports Coach
// active and an operator owner is known. The layout store deliberately does not
// persist a "coach" section, so a reload starts from Home; this hook only keeps
// the section in-session (#1543). While the runtime status is still pending or
// degrades to a retained receipt, a saved "coach" section is kept instead of
// being evicted to Home, and falls back to Home only once the live status has
// arrived and confirmed Coach is off. While the status is pending, the pane is
// not offered and Home is shown.
import { useEffect, useState } from "react";

import type { RuntimeReceipt } from "../components/cockpit/cockpitViewTypes";
import { useCockpitLayoutStore } from "../stores/cockpitLayoutStore";
import type { CockpitSection } from "../stores/cockpitLayoutStore";

export interface CoachSectionInputs {
  savedSection: CockpitSection;
  runtimeReceipt: RuntimeReceipt | null;
  attentionOwnerKey: string | null;
}

export interface CoachPaletteRecord {
  ownerKey: string;
  id: string;
  selection: number;
}

export interface CoachSection {
  coachAvailable: boolean;
  activeSection: CockpitSection;
  coachPaletteRecord: CoachPaletteRecord | null;
  /** Records a palette pick for the current owner; false when Coach is unavailable. */
  selectCoachRecord: (recordId: string) => boolean;
}

export function useCoachSection({ savedSection, runtimeReceipt, attentionOwnerKey }: CoachSectionInputs): CoachSection {
  const coachAvailable = runtimeReceipt?.source === "runtime_status" && runtimeReceipt.status.coach_active === true
    && attentionOwnerKey !== null;
  const runtimeStatusArrived = runtimeReceipt?.source === "runtime_status";
  const activeSection = savedSection === "coach" && !coachAvailable ? "home" : savedSection;
  const [coachPaletteRecord, setCoachPaletteRecord] = useState<CoachPaletteRecord | null>(null);
  useEffect(() => {
    if (savedSection === "coach" && runtimeStatusArrived && !coachAvailable) {
      useCockpitLayoutStore.getState().setActiveSection("home");
    }
  }, [coachAvailable, runtimeStatusArrived, savedSection]);
  const selectCoachRecord = (recordId: string): boolean => {
    if (!attentionOwnerKey || !coachAvailable) return false;
    setCoachPaletteRecord(current => ({ ownerKey: attentionOwnerKey, id: recordId, selection: (current?.selection ?? 0) + 1 }));
    return true;
  };
  return { coachAvailable, activeSection, coachPaletteRecord, selectCoachRecord };
}
