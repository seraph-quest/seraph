import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import { useCoachSection, type CoachSectionInputs } from "./useCoachSection";
import type { RuntimeReceipt } from "../components/cockpit/cockpitViewTypes";
import { useCockpitLayoutStore } from "../stores/cockpitLayoutStore";

function receipt(coachActive: boolean, source: RuntimeReceipt["source"] = "runtime_status"): RuntimeReceipt {
  return { source, status: { coach_active: coachActive } as RuntimeReceipt["status"] };
}

function inputs(overrides: Partial<CoachSectionInputs> = {}): CoachSectionInputs {
  return { savedSection: "work", runtimeReceipt: receipt(true), attentionOwnerKey: "operator:a:session-1", ...overrides };
}

describe("useCoachSection", () => {
  beforeEach(() => {
    useCockpitLayoutStore.setState({ activeSection: "work" });
  });

  it("offers Coach only for a live runtime receipt with Coach active and a known owner", () => {
    expect(renderHook(() => useCoachSection(inputs())).result.current.coachAvailable).toBe(true);
    expect(renderHook(() => useCoachSection(inputs({ runtimeReceipt: receipt(false) }))).result.current.coachAvailable).toBe(false);
    expect(renderHook(() => useCoachSection(inputs({ runtimeReceipt: receipt(true, "retained") }))).result.current.coachAvailable).toBe(false);
    expect(renderHook(() => useCoachSection(inputs({ runtimeReceipt: null }))).result.current.coachAvailable).toBe(false);
    expect(renderHook(() => useCoachSection(inputs({ attentionOwnerKey: null }))).result.current.coachAvailable).toBe(false);
  });

  it("falls a saved Coach section back to Home while Coach is unavailable", () => {
    useCockpitLayoutStore.setState({ activeSection: "coach" });
    const { result } = renderHook(() => useCoachSection(inputs({ savedSection: "coach", runtimeReceipt: receipt(false) })));
    expect(result.current.activeSection).toBe("home");
    expect(useCockpitLayoutStore.getState().activeSection).toBe("home");
  });

  it("keeps a saved Coach section while Coach is available", () => {
    useCockpitLayoutStore.setState({ activeSection: "coach" });
    const { result } = renderHook(() => useCoachSection(inputs({ savedSection: "coach" })));
    expect(result.current.activeSection).toBe("coach");
    expect(useCockpitLayoutStore.getState().activeSection).toBe("coach");
  });

  it("records palette picks for the current owner and bumps the selection each time", () => {
    const { result } = renderHook(() => useCoachSection(inputs()));
    let accepted = false;
    act(() => { accepted = result.current.selectCoachRecord("rec-1"); });
    expect(accepted).toBe(true);
    expect(result.current.coachPaletteRecord).toEqual({ ownerKey: "operator:a:session-1", id: "rec-1", selection: 1 });
    act(() => { result.current.selectCoachRecord("rec-1"); });
    expect(result.current.coachPaletteRecord).toEqual({ ownerKey: "operator:a:session-1", id: "rec-1", selection: 2 });
  });

  it("refuses a palette pick while Coach is unavailable", () => {
    const { result } = renderHook(() => useCoachSection(inputs({ runtimeReceipt: receipt(false) })));
    let accepted = true;
    act(() => { accepted = result.current.selectCoachRecord("rec-1"); });
    expect(accepted).toBe(false);
    expect(result.current.coachPaletteRecord).toBeNull();
  });
});
